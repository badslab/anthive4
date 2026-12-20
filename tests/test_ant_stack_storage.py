"""ant-stack and named buckets (doc/DESIGN_multi_bucket.md, doc/DEPLOY_CONTAINERS.md "Buckets"): the site.yaml
``storage:`` block, rendering it per role with the key pair that role uses, the key checks, the bucket marker
check and the advice for collections that name an unconfigured bucket. No network: markers come from a fake
client set in ``MARKER_PROBE_CLIENT``.
"""
from __future__ import annotations

import json

import pytest
import yaml

from test_ant_stack_artefacts import _configs, _keys, _write_site
from test_ant_stack_artefacts import ant_stack  # noqa: F401  (fixture)

STORAGE = {
    'default_bucket': 'lab',
    'buckets': {
        'lab': {'endpoint': 's3.example.org', 'bucket': 'phys-lab', 'region': 'eu'},
        'partner': {'endpoint': 's3.example.org', 'bucket': 'phys-partner', 'mode': 'ro'},
        'ext': {'endpoint': 'other.example.org', 'bucket': 'ext'},
    },
}


def _storage_site(ant_stack, tmp_path, storage=None, keys=True, **overrides):
    site = ant_stack.load_site(_write_site(tmp_path, storage=storage or STORAGE, **overrides))
    ant_stack.ensure_secrets(site)
    if keys:
        _keys(site['_state'], s3_access_key_id='LAB-RW', s3_secret_access_key='LAB-RW-SECRET',
              s3_partner_read_access_key_id='PART-RO', s3_partner_read_secret_access_key='PART-RO-SECRET',
              s3_ext_access_key_id='EXT-RW', s3_ext_secret_access_key='EXT-RW-SECRET')
    return site


def test_storage_fills_the_s3_location_from_the_default_bucket(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path)
    assert site['s3']['enabled'] is True
    assert (site['s3']['bucket'], site['s3']['prefix'], site['s3']['endpoint']) == ('phys-lab', '', 's3.example.org')
    assert ant_stack.watch_prefixes(site) == ('__incoming/', '')


def test_ingest_gets_every_bucket_with_its_own_pair_and_the_web_none(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path)
    _stack, configs = _configs(ant_stack, site)
    ingest = configs['ingest']['storage']
    assert ingest['default_bucket'] == 'lab'
    assert ingest['buckets']['lab']['access_key_id'] == 'LAB-RW'
    assert ingest['buckets']['partner']['access_key_id'] == 'PART-RO'     # ro: the read pair is enough
    assert ingest['buckets']['partner']['mode'] == 'ro'
    assert ingest['buckets']['ext']['access_key_id'] == 'EXT-RW' and ingest['buckets']['ext']['prefix'] == ''
    assert configs['ingest']['s3']['bucket'] == 'phys-lab' and configs['ingest']['s3']['access_key_id'] == 'LAB-RW'
    assert 'storage' not in configs['serve'] or configs['serve']['storage'] is None
    rendered = yaml.safe_dump(configs['serve'])
    assert 'LAB-RW' not in rendered and 'EXT-RW' not in rendered


def test_keys_in_site_yaml_are_refused(ant_stack, tmp_path):
    storage = json.loads(json.dumps(STORAGE))
    storage['buckets']['ext']['secret_access_key'] = 'inline'
    with pytest.raises(ant_stack.SiteError, match='never go into site.yaml'):
        ant_stack.load_site(_write_site(tmp_path, storage=storage))


@pytest.mark.parametrize('s3_block', [{'bucket': 'elsewhere'}, {'prefix': 'other'},
                                      {'endpoint': 'https://third.example.org'}])
def test_an_s3_location_that_disagrees_with_the_default_bucket_is_refused(ant_stack, tmp_path, s3_block):
    with pytest.raises(ant_stack.SiteError, match='storage_conflicts_s3'):
        ant_stack.load_site(_write_site(tmp_path, storage=STORAGE, s3=s3_block))


def test_an_s3_location_that_agrees_is_accepted(ant_stack, tmp_path):
    site = ant_stack.load_site(_write_site(tmp_path, storage=STORAGE,
                                           s3={'bucket': 'phys-lab', 'endpoint': 's3.example.org'}))
    assert site['s3']['bucket'] == 'phys-lab' and site['s3']['prefix'] == ''


def test_a_bad_storage_block_is_a_site_error(ant_stack, tmp_path):
    with pytest.raises(ant_stack.SiteError):
        ant_stack.load_site(_write_site(tmp_path, storage={'default_bucket': 'nope', 'buckets': STORAGE['buckets']}))


def test_a_missing_bucket_key_is_a_problem_with_an_id(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path, keys=False)
    _keys(site['_state'], s3_access_key_id='LAB-RW', s3_secret_access_key='LAB-RW-SECRET')
    problems = ant_stack._check_s3(site)
    assert sorted(problem.id for problem in problems) == ['bucket_key_missing', 'bucket_key_missing']
    text = ' '.join(problems)
    assert "'partner'" in text and "'ext'" in text and 's3_ext_access_key_id' in text
    _keys(site['_state'], s3_partner_read_access_key_id='P', s3_partner_read_secret_access_key='S',
          s3_ext_access_key_id='E', s3_ext_secret_access_key='S')
    assert ant_stack._check_s3(site) == []


def test_the_api_read_access_needs_a_read_pair_per_bucket(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path, s3={'api_access': 'read'})
    ids = [problem.id for problem in ant_stack._check_s3(site)]
    assert ids == ['bucket_key_missing', 'bucket_key_missing']    # lab and ext have no read pair; partner does


def test_the_removed_shared_block_is_dropped_with_a_warning(ant_stack, tmp_path, capsys):
    ant_stack._WARNED_REMOVED_KEYS.discard('s3.shared')
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org',
                                                         'bucket': 'b', 'prefix': 'x',
                                                         'shared': {'enabled': True}}))
    assert 'shared' not in site['s3']
    assert 's3.shared in site.yaml is ignored' in capsys.readouterr().err


# ── markers ──────────────────────────────────────────────────────────────────────


class MarkerClient:
    """Answers get_object for marker keys from a dict; anything else is a programming error here."""

    def __init__(self, markers):
        self.markers = markers
        self.calls = []

    def get_object(self, Bucket, Key):  # noqa: N803
        self.calls.append((Bucket, Key))
        if (Bucket, Key) not in self.markers:
            error = type('NoSuchKey', (Exception,), {})('not found')
            error.response = {'Error': {'Code': 'NoSuchKey'}}
            raise error
        body = self.markers[(Bucket, Key)]
        return {'Body': type('Body', (), {'read': staticmethod(lambda: body)})()}


def _marker(name, writer):
    return json.dumps({'format': 'anthive.bucket/1', 'name': name, 'writer': writer,
                       'created': '2026-12-19T00:00:00Z'}).encode()


@pytest.fixture
def probe(ant_stack, monkeypatch):
    def install(markers):
        client = MarkerClient(markers)
        monkeypatch.setattr(ant_stack, 'MARKER_PROBE_CLIENT', lambda site, entry: client)
        return client
    return install


def test_markers_that_match_say_nothing(ant_stack, tmp_path, probe):
    site = _storage_site(ant_stack, tmp_path)
    client = probe({('phys-lab', '_anthive_bucket.json'): _marker('lab', 'unit'),
                    ('phys-partner', '_anthive_bucket.json'): _marker('partner', 'partner-site'),
                    ('ext', '_anthive_bucket.json'): _marker('ext', 'unit')})
    assert ant_stack.bucket_marker_check(site) == []
    assert len(client.calls) == 3


def test_marker_verdicts_become_problems_and_advice(ant_stack, tmp_path, probe):
    site = _storage_site(ant_stack, tmp_path)
    probe({('phys-lab', '_anthive_bucket.json'): _marker('lab', 'someone-else'),
           ('ext', '_anthive_bucket.json'): _marker('elsewhere', 'unit')})     # partner: no marker, ro: fine
    problems = {problem.id: problem for problem in ant_stack.bucket_marker_check(site)}
    assert set(problems) == {'bucket_marker_other_writer', 'bucket_marker_wrong_name'}
    assert all(problem.scope == 'site' for problem in problems.values())
    assert ant_stack.failing_for_check(list(problems.values()))


def test_a_missing_marker_on_a_writable_bucket_is_advice(ant_stack, tmp_path, probe):
    site = _storage_site(ant_stack, tmp_path)
    probe({('phys-partner', '_anthive_bucket.json'): _marker('partner', 'partner-site')})
    advice = ant_stack.bucket_marker_check(site)
    assert sorted(item.id for item in advice) == ['bucket_marker_missing', 'bucket_marker_missing']
    assert all(item.scope == ant_stack.ADVICE_SCOPE for item in advice)
    assert ant_stack.blocking_for_up(advice) == []
    assert 'init-bucket' in advice[0]


def test_a_legacy_site_has_no_marker_check(ant_stack, tmp_path, probe):
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org',
                                                         'bucket': 'b', 'prefix': 'x'}))
    ant_stack.ensure_secrets(site)
    _keys(site['_state'], s3_access_key_id='K', s3_secret_access_key='S')
    client = probe({})
    assert ant_stack.bucket_marker_check(site) == [] and client.calls == []


def test_a_collection_that_names_an_unconfigured_bucket_is_advice(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path)
    store = site['_h5adstore']
    for group, line in (('Known', 'bucket: ext\n'), ('Default', ''), ('Lost', 'bucket: gone\n')):
        (store / group).mkdir()
        (store / group / 'index.md').write_text(f'---\ngroup: {group}\n{line}---\n')
    (store / '_staging').mkdir()
    (store / '_staging' / 'index.md').write_text('---\nbucket: gone\n---\n')
    advice = ant_stack.bucket_collection_advice(site)
    assert [item.id for item in advice] == ['bucket_not_configured']
    assert 'Lost' in advice[0] and "'gone'" in advice[0] and '_staging' not in advice[0]
    assert advice[0].scope == ant_stack.ADVICE_SCOPE


def test_a_keyless_site_gets_no_bucket_not_configured_advice(ant_stack, tmp_path):
    """s3.enabled false and no storage: block (keyless containers, the buckets live in the host's own
    anthive.yaml): collections that name buckets are not reported, by the advice nor by the whole check."""
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': False}))
    ant_stack.ensure_secrets(site)
    store = site['_h5adstore']
    for group, line in (('Own', 'bucket: bds2\n'), ('Copied', 'bucket: bds1\n')):
        (store / group).mkdir()
        (store / group / 'index.md').write_text(f'---\ngroup: {group}\n{line}---\n')
    assert ant_stack.bucket_collection_advice(site) == []
    assert not any(getattr(item, 'id', '').startswith('bucket_') for item in ant_stack.check(site))


@pytest.mark.parametrize('prefix', ['lab', 'lab/', '/x/y/'])
def test_a_bucket_with_a_prefix_is_refused(ant_stack, tmp_path, prefix):
    storage = json.loads(json.dumps(STORAGE))
    storage['buckets']['partner']['prefix'] = prefix
    with pytest.raises(ant_stack.SiteError, match=r'bucket_prefix_not_allowed') as raised:
        ant_stack.load_site(_write_site(tmp_path, storage=storage))
    assert 'storage.buckets.partner.prefix' in str(raised.value)


def test_an_empty_prefix_is_accepted(ant_stack, tmp_path):
    storage = json.loads(json.dumps(STORAGE))
    storage['buckets']['partner']['prefix'] = ''
    storage['buckets']['ext']['prefix'] = '/'
    assert ant_stack.load_site(_write_site(tmp_path, storage=storage))['s3']['bucket'] == 'phys-lab'


@pytest.mark.parametrize('endpoint', ['s3.example.org', 'https://s3.example.org/'])
def test_two_named_buckets_in_one_physical_bucket_are_refused(ant_stack, tmp_path, endpoint):
    storage = json.loads(json.dumps(STORAGE))
    storage['buckets']['partner'].update(bucket='phys-lab', endpoint=endpoint)
    with pytest.raises(ant_stack.SiteError, match='bucket_shared_physical') as raised:
        ant_stack.load_site(_write_site(tmp_path, storage=storage))
    assert "'phys-lab'" in str(raised.value)


def test_every_offending_bucket_entry_is_named_in_one_refusal(ant_stack, tmp_path, monkeypatch, capsys):
    """Release check 2.54.1: the refusal named only the first entry, so a site fixed one entry per run."""
    storage = json.loads(json.dumps(STORAGE))
    storage['buckets']['partner']['prefix'] = 'p'
    storage['buckets']['ext']['prefix'] = 'e/'
    storage['buckets']['copy'] = {'endpoint': 'https://s3.example.org', 'bucket': 'phys-lab'}
    storage['buckets']['again'] = {'endpoint': 's3.example.org', 'bucket': 'phys-lab'}
    with pytest.raises(ant_stack.SiteProblems) as raised:
        ant_stack.load_site(_write_site(tmp_path, storage=storage))
    found = [(problem.id, str(problem)) for problem in raised.value.problems]
    assert [problem_id for problem_id, _ in found] == ['bucket_shared_physical', 'bucket_prefix_not_allowed',
                                                       'bucket_shared_physical', 'bucket_prefix_not_allowed']
    text = str(raised.value)
    for needle in ('storage.buckets.ext.prefix', 'storage.buckets.partner.prefix', 'storage.buckets.again and '
                   'storage.buckets.copy', 'storage.buckets.again and storage.buckets.lab'):
        assert needle in text
    monkeypatch.setattr('sys.argv', ['ant-stack', '--site', str(tmp_path / 'site.yaml'), 'check'])
    assert ant_stack.main() == 2
    err = capsys.readouterr().err
    assert 'site.yaml has 4 problem(s)' in err
    assert err.count('PROBLEM  [bucket_prefix_not_allowed]') == 2 and err.count('PROBLEM  [bucket_shared_physical]') == 2


def test_a_yaml_syntax_error_is_one_line_with_file_line_and_column(ant_stack, tmp_path, monkeypatch, capsys):
    """Release check 2.54.1: a site.yaml with a syntax error ended `check` in a traceback."""
    path = tmp_path / 'site.yaml'
    path.write_text('site:\n  name: lab\ns3:\n  enabled: false\n   bucket: [oops\n')
    monkeypatch.setattr('sys.argv', ['ant-stack', '--site', str(path), 'check'])
    assert ant_stack.main() == 2
    out = capsys.readouterr()
    lines = out.err.strip().splitlines()
    assert len(lines) == 1 and 'Traceback' not in out.err + out.out
    assert lines[0].startswith(f'[ant-stack] ERROR: {path}:5:')
    assert 'YAML syntax error' in lines[0]


def test_one_physical_name_at_two_endpoints_is_still_the_config_refusal(ant_stack, tmp_path):
    storage = json.loads(json.dumps(STORAGE))
    storage['buckets']['partner'].update(bucket='ext')            # ext lives at other.example.org
    with pytest.raises(ant_stack.SiteError, match='two endpoints'):
        ant_stack.load_site(_write_site(tmp_path, storage=storage))


def test_a_legacy_prefix_without_storage_still_works(ant_stack, tmp_path):
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org',
                                                         'bucket': 'b', 'prefix': 'intern'}))
    assert site['s3']['prefix'] == 'intern' and site.get('_storage') is None
    assert ant_stack.bucket_layout_advice(site) == []


def test_an_explicit_s3_enabled_false_conflicts_but_the_default_does_not(ant_stack, tmp_path):
    with pytest.raises(ant_stack.SiteError, match='storage_conflicts_s3'):
        ant_stack.load_site(_write_site(tmp_path, storage=STORAGE, s3={'enabled': False}))
    assert ant_stack.load_site(_write_site(tmp_path, storage=STORAGE))['s3']['enabled'] is True


# ── holds ────────────────────────────────────────────────────────────────────────


def _holds_storage(**holds):
    block = json.loads(json.dumps(STORAGE))
    for name, value in holds.items():
        block['buckets'][name]['holds'] = value
    return block


def _dataset_in(store, group, bucket, agreement, access):
    (store / group).mkdir()
    (store / group / 'index.md').write_text(f'---\ngroup: {group}\nbucket: {bucket}\n---\n')
    (store / group / 'ds.md').write_text('---\nid: ds\n---\n')
    (store / group / 'ds.h5ad').write_bytes(b'')
    (store / group / 'ds.h5ad.mus').write_text(f'agreement={agreement}\naccess={access}\n')


def test_a_dataset_that_does_not_fit_its_buckets_holds_is_advice(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path, storage=_holds_storage(ext='open', partner='restricted'))
    store = site['_h5adstore']
    _dataset_in(store, 'Syn', 'ext', 'synapse', 'internal')          # restricted agreement in an open bucket
    _dataset_in(store, 'Pub', 'partner', 'synapse', 'public')        # public dataset in a restricted bucket
    _dataset_in(store, 'Fine', 'ext', 'cellxgene', 'internal')
    advice = ant_stack.bucket_holds_advice(site)
    assert [item.id for item in advice] == ['bucket_holds_mismatch', 'bucket_holds_mismatch']
    text = ' '.join(advice)
    assert 'Pub/ds' in text and 'Syn/ds' in text and 'Fine' not in text and 'not a placement rule' in text
    assert all(item.scope == ant_stack.ADVICE_SCOPE for item in advice)
    assert ant_stack.blocking_for_up(advice) == []


def test_no_holds_means_no_check(ant_stack, tmp_path):
    site = _storage_site(ant_stack, tmp_path)
    _dataset_in(site['_h5adstore'], 'Syn', 'ext', 'synapse', 'public')
    assert ant_stack.bucket_holds_advice(site) == []

# ── copied datasets ──────────────────────────────────────────────────────────────


class OwnerBucketClient:
    """HEAD and GET over a dict of ``(bucket, key) -> (body, metadata)``; a key that is absent is NoSuchKey."""

    def __init__(self, objects):
        self.objects = objects

    def _find(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            error = type('NoSuchKey', (Exception,), {})('not found')
            error.response = {'Error': {'Code': 'NoSuchKey'}}
            raise error
        return self.objects[(Bucket, Key)]

    def head_object(self, Bucket, Key):  # noqa: N803
        body, metadata = self._find(Bucket, Key)
        return {'ETag': f'"{len(body):032d}"', 'ContentLength': len(body), 'Metadata': metadata}

    def get_object(self, Bucket, Key):  # noqa: N803
        body, _ = self._find(Bucket, Key)
        return {'Body': type('Body', (), {'read': staticmethod(lambda: body)})()}


def _copy(site, access='internal', source_access='internal', **source_overrides):
    store = site['_h5adstore']
    folder = store / 'Shared'
    folder.mkdir(exist_ok=True)
    (folder / 'index.md').write_text('---\ngroup: Shared\ngroup_id: SHA\nbucket: partner\n---\n')
    source = {'site': 'partner-site', 'db_id': 'SHA/data', 'bucket': 'partner', 'access': source_access,
              'duckdb_etag': f'{len(b"duck"):032d}'}
    source.update(source_overrides)
    (folder / 'data.md').write_text('---\n' + yaml.safe_dump({'id': 'DAT', 'source': source}) + '---\n')
    (folder / 'data.h5ad.mus').write_text(f'access={access}\nagreement=vib\n')
    return folder


def _owner(ant_stack, monkeypatch, mus='access=internal\nagreement=vib\n', duckdb=b'duck'):
    objects = {('phys-partner', 'Shared/data.duckdb'): (duckdb, {}),
               ('phys-partner', 'Shared/data.h5ad.mus'): (mus.encode(), {})}
    client = OwnerBucketClient(objects)
    monkeypatch.setattr(ant_stack, 'MARKER_PROBE_CLIENT', lambda site, entry: client)
    return objects


def test_a_site_without_copies_has_no_copied_check(ant_stack, tmp_path, monkeypatch):
    site = _storage_site(ant_stack, tmp_path)
    _owner(ant_stack, monkeypatch)
    assert ant_stack.copied_dataset_check(site) == []


def test_a_copy_that_matches_its_owner_says_nothing(ant_stack, tmp_path, monkeypatch):
    site = _storage_site(ant_stack, tmp_path)
    _copy(site)
    _owner(ant_stack, monkeypatch)
    assert ant_stack.copied_dataset_check(site) == []


def test_a_copy_more_open_than_its_owner_is_a_blocking_problem(ant_stack, tmp_path, monkeypatch):
    site = _storage_site(ant_stack, tmp_path)
    _copy(site, access='public', source_access='internal')
    _owner(ant_stack, monkeypatch, mus='access=public\nagreement=vib\n')
    problems = {item.id: item for item in ant_stack.copied_dataset_check(site)}
    assert 'copy_access_more_open' in problems and problems['copy_access_more_open'].scope == 'site'
    assert ant_stack.failing_for_check(list(problems.values()))


def test_an_incomplete_source_block_is_a_problem(ant_stack, tmp_path, monkeypatch):
    site = _storage_site(ant_stack, tmp_path)
    _copy(site, bucket='')
    _owner(ant_stack, monkeypatch)
    assert 'source_incomplete' in {item.id for item in ant_stack.copied_dataset_check(site)}


def test_owner_changes_are_advice_and_never_block_up(ant_stack, tmp_path, monkeypatch):
    site = _storage_site(ant_stack, tmp_path)
    _copy(site)
    _owner(ant_stack, monkeypatch, mus='access=internal\nagreement=other\n', duckdb=b'duckdb-changed')
    advice = ant_stack.copied_dataset_check(site)
    assert {item.id for item in advice} == {'source_data_changed', 'source_terms_changed'}
    assert all(item.scope == ant_stack.ADVICE_SCOPE for item in advice)
    assert ant_stack.blocking_for_up(advice) == []
    assert all('Shared/data.md' in item for item in advice)


def test_an_owner_object_that_is_gone_is_advice_unavailable(ant_stack, tmp_path, monkeypatch):
    site = _storage_site(ant_stack, tmp_path)
    _copy(site)
    objects = _owner(ant_stack, monkeypatch)
    del objects[('phys-partner', 'Shared/data.duckdb')]
    advice = ant_stack.copied_dataset_check(site)
    assert [item.id for item in advice] == ['copied_dataset_unavailable']
    assert 'missing' in advice[0]


def test_a_legacy_site_still_checks_the_access_rule(ant_stack, tmp_path):
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org',
                                                         'bucket': 'b', 'prefix': 'x'}))
    ant_stack.ensure_secrets(site)
    _copy(site, access='public', source_access='internal')
    assert [item.id for item in ant_stack.copied_dataset_check(site)] == ['copy_access_more_open']


def _keyless_site(ant_stack, tmp_path):
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': False}))
    ant_stack.ensure_secrets(site)
    return site


def _status_file(site, rows, checked_at=None):
    """A host status file as ``ant share status --write-status`` writes it."""
    import share
    from datetime import datetime, timezone
    now = checked_at or datetime.now(timezone.utc)
    stamp = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    document = {'format': share.STATUS_FORMAT, 'site': 'unit', 'checked_at': stamp, 'copies': [
        {'rel_md': rel, 'db_id': 'SHA/data', 'owner_site': 'partner-site', 'bucket': 'partner', 'probe': probe,
         'deviations': [{'code': code, 'message': f'{code} message'} for code in codes], 'checked_at': stamp}
        for rel, probe, codes in rows]}
    path = ant_stack_status_path(site)
    path.write_text(json.dumps(document))
    return path


def ant_stack_status_path(site):
    return site['_state'] / 'share_status.json'


def test_a_keyless_site_with_copies_reads_the_host_status_file(ant_stack, tmp_path):
    """Release check 2.54.1: with S3 off, `check` compared nothing and said nothing about copies."""
    site = _keyless_site(ant_stack, tmp_path)
    _copy(site)
    assert ant_stack.host_share_status_file(site) == ant_stack_status_path(site)
    missing = ant_stack.copied_dataset_check(site)
    assert [item.id for item in missing] == ['share_status_missing']
    assert all(item.scope == ant_stack.ADVICE_SCOPE for item in missing)

    _status_file(site, [('Shared/data.md', 'ok', ['source_data_changed', 'source_terms_changed'])])
    advice = ant_stack.copied_dataset_check(site)
    assert [item.id for item in advice] == ['source_data_changed', 'source_terms_changed']
    assert 'Shared/data.md (from site partner-site): source_data_changed message' in advice[0]
    assert ant_stack.blocking_for_up(advice) == [] and ant_stack.failing_for_check(advice) == []

    _status_file(site, [('Shared/data.md', 'forbidden', [])])
    assert [item.id for item in ant_stack.copied_dataset_check(site)] == ['copied_dataset_unavailable']

    _status_file(site, [('Other/x.md', 'ok', [])])
    assert [item.id for item in ant_stack.copied_dataset_check(site)] == ['share_status_missing']


def test_a_stale_or_bad_status_file_is_advice(ant_stack, tmp_path):
    from datetime import datetime, timedelta, timezone

    import share
    site = _keyless_site(ant_stack, tmp_path)
    _copy(site)
    old = datetime.now(timezone.utc) - share.STATUS_MAX_AGE - timedelta(hours=1)
    _status_file(site, [('Shared/data.md', 'ok', ['source_data_changed'])], checked_at=old)
    stale = ant_stack.copied_dataset_check(site)
    assert [item.id for item in stale] == ['share_status_stale']           # its deviations are not passed on
    assert 'has checked_at ' in stale[0] and 'more than 2 days ago' in stale[0]
    assert '0:00:00' not in stale[0]
    ant_stack_status_path(site).write_text('{not json')
    assert [item.id for item in ant_stack.copied_dataset_check(site)] == ['share_status_unreadable']


def test_a_keyless_copy_more_open_than_its_owner_still_blocks(ant_stack, tmp_path):
    site = _keyless_site(ant_stack, tmp_path)
    _copy(site, access='public', source_access='internal')
    ids = [item.id for item in ant_stack.copied_dataset_check(site)]
    assert ids == ['copy_access_more_open', 'share_status_missing']


def test_a_keyless_site_without_copies_has_no_status_advice(ant_stack, tmp_path):
    assert ant_stack.copied_dataset_check(_keyless_site(ant_stack, tmp_path)) == []


def _own_dataset(site):
    folder = site['_h5adstore'] / 'Own'
    folder.mkdir(exist_ok=True)
    (folder / 'mine.md').write_text('---\nid: MIN\n---\n')
    return folder / 'mine.md'


def test_missing_duckdbs_on_a_keyless_site_point_at_the_host_cron(ant_stack, tmp_path):
    """Release check 2.54.1 (J): with S3 off, check asked for s3.api_access: read and `ant-stack ingest -- ant
    sync pull`, neither of which works on a keyless site."""
    site = _keyless_site(ant_stack, tmp_path)
    mds = [_copy(site) / 'data.md', _own_dataset(site)]
    lines = ant_stack.missing_duckdb_advice(site, mds)
    assert len(lines) == 2
    assert lines[0].startswith('1 copied dataset(s) have no local .duckdb. S3 is off (keyless): the hourly host cron line')
    assert lines[1].startswith('1 of 2 datasets have no local .duckdb and S3 is off: they are not served')
    for line in lines:
        assert '`ant sync pull --no-library --include-duckdb --include-copies --placed-marker ...` with the host config' in line
        assert 'api_access' not in line and 'ant-stack ingest -- ant sync pull' not in line
    assert 'unavailable until then' in lines[0]


def test_missing_own_duckdbs_with_s3_off_also_name_ant_convert(ant_stack, tmp_path):
    """Post-tag scratch check 2.54.1: the guide's "Without access" site (S3 off, no bucket, no host cron) was
    sent only to the keyless host cron; its datasets are built with `ant convert`."""
    site = _keyless_site(ant_stack, tmp_path)
    lines = ant_stack.missing_duckdb_advice(site, [_own_dataset(site)])
    assert len(lines) == 1
    assert '`ant-stack ingest -- ant convert ...`' in lines[0]
    assert '"Convert your own .h5ad"' in lines[0]
    assert 'on a keyless site, placed by the hourly host cron' in lines[0]


def test_missing_duckdbs_on_a_site_with_s3_keep_their_advice(ant_stack, tmp_path):
    site = ant_stack.load_site(_write_site(tmp_path, s3={'enabled': True, 'endpoint': 's3.example.org',
                                                         'bucket': 'b'}))
    ant_stack.ensure_secrets(site)
    mds = [_copy(site) / 'data.md', _own_dataset(site)]
    lines = ant_stack.missing_duckdb_advice(site, mds)
    assert 'needs s3.api_access: read' in lines[0]
    assert '`ant-stack ingest -- ant sync pull --include-duckdb`' in lines[1]


def test_probe_client_has_short_timeouts_and_one_attempt(ant_stack, monkeypatch):
    """An unreachable endpoint must not stall `check` or `up` for minutes (scratch check 2026-12-20)."""
    monkeypatch.setattr(ant_stack, 'MARKER_PROBE_CLIENT', None)
    client = ant_stack._probe_client({}, {'endpoint': 'http://127.0.0.1:9', 'access_key_id': 'k',
                                          'secret_access_key': 's', 'use_path_style': True})
    config = client.meta.config
    assert config.connect_timeout == ant_stack.PROBE_CONNECT_SECONDS <= 10
    assert config.read_timeout == ant_stack.PROBE_READ_SECONDS <= 30
    assert config.retries.get('total_max_attempts', config.retries.get('max_attempts', 0) + 1) <= 2
    assert config.s3['addressing_style'] == 'path'
