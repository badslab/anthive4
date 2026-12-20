"""lib/storage_ops.py, lib/storage_holds.py and the move / drop-old / drop-collection commands of
bin/ops/ant-storage (doc/DESIGN_multi_bucket.md, phase 2): plans, dry runs, every refusal, the verified apply
steps, resumption, the audit line and the ``holds:`` check. An in-memory S3 behind the real router and gate; no
network.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

import config
import s3_gate
import storage
import storage_holds
import storage_ops

REPO = Path(__file__).resolve().parent.parent
SITE = 'lab-site'


class MemoryS3:
    """The boto3 calls storage_ops uses, over a dict keyed by (bucket, key)."""

    def __init__(self) -> None:
        self.objects: Dict[tuple, Dict[str, Any]] = {}
        self.deleted: list = []

    def put(self, bucket: str, key: str, body: bytes, metadata: Dict[str, str] | None = None) -> None:
        self.objects[(bucket, key)] = {'body': body, 'metadata': dict(metadata or {})}

    def keys(self, bucket: str, prefix: str = '') -> list:
        return sorted(key for (name, key) in self.objects if name == bucket and key.startswith(prefix))

    def get_paginator(self, name: str):
        fake = self

        class Paginator:
            def paginate(self, Bucket, Prefix=''):  # noqa: N803
                return [{'Contents': [{'Key': key, 'Size': len(fake.objects[(Bucket, key)]['body'])}
                                      for key in fake.keys(Bucket, Prefix)]}]
        return Paginator()

    def head_object(self, Bucket, Key):  # noqa: N803
        if (Bucket, Key) not in self.objects:
            error = Exception('not found')
            error.response = {'Error': {'Code': '404'}}
            raise error
        entry = self.objects[(Bucket, Key)]
        return {'ContentLength': len(entry['body']), 'Metadata': dict(entry['metadata']), 'ETag': '"x"'}

    def get_object(self, Bucket, Key, **kwargs):  # noqa: N803
        import io
        if (Bucket, Key) not in self.objects:
            error = Exception('NoSuchKey')
            error.response = {'Error': {'Code': 'NoSuchKey'}}
            raise error
        return {'Body': io.BytesIO(self.objects[(Bucket, Key)]['body'])}

    def put_object(self, Bucket, Key, Body, **kwargs):  # noqa: N803
        self.put(Bucket, Key, Body)

    def copy(self, CopySource, Bucket, Key, ExtraArgs=None, **kwargs):  # noqa: N803
        source = self.objects[(CopySource['Bucket'], CopySource['Key'])]
        self.put(Bucket, Key, source['body'], (ExtraArgs or {}).get('Metadata', source['metadata']))

    def delete_objects(self, Bucket, Delete):  # noqa: N803
        for entry in Delete['Objects']:
            self.objects.pop((Bucket, entry['Key']), None)
            self.deleted.append((Bucket, entry['Key']))
        return {}


def _bucket(physical: str, prefix: str, mode: str = 'rw', holds: str = 'any') -> dict:
    return {'bucket': physical, 'prefix': prefix, 'mode': mode, 'holds': holds, 'access_key_id': 'K',
            'secret_access_key': 'S'}


def _cfg(tmp_path: Path, **overrides) -> dict:
    buckets = {'lab': _bucket('phys', 'lab'), 'lab2': _bucket('phys', 'lab2'), 'ext': _bucket('ext', ''),
               'frozen': _bucket('phys', 'frozen', 'ro')}
    buckets.update(overrides)
    return {'h5adstore': str(tmp_path / 'store'), 'state_dir': str(tmp_path / 'state'),
            'datasets_deposit_site_id': SITE, 'storage': {'default_bucket': 'lab', 'buckets': buckets}}


def _dataset(store: Path, group: str, name: str = 'ds', extra: str = '') -> Path:
    md = store / group / f'{name}.md'
    md.write_text(f'---\nid: {name}\n{extra}---\n')
    return md


@pytest.fixture(autouse=True)
def _fresh_markers():
    storage.forget_cached_markers()
    yield
    storage.forget_cached_markers()


class World:
    """A store with collection G (in bucket lab) and its objects, an in-memory S3 with every marker."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.store = tmp_path / 'store'
        self.state = tmp_path / 'state'
        (self.store / 'G').mkdir(parents=True)
        (self.store / 'G' / 'index.md').write_text('---\ngroup: G\nbucket: lab\n# keep\n---\nText.\n')
        _dataset(self.store, 'G')
        self.cfg = _cfg(tmp_path)
        config.apply_storage(self.cfg)
        self.s3 = MemoryS3()
        for name, bucket in (('lab', 'phys'), ('lab2', 'phys'), ('ext', 'ext')):
            prefix = '' if name == 'ext' else name + '/'
            self.s3.put(bucket, prefix + '_anthive_bucket.json', storage.marker_body(name, SITE))
        self.s3.put('phys', 'frozen/_anthive_bucket.json', storage.marker_body('frozen', 'other-site'))
        self.body = b'h5ad-bytes' * 50
        self.s3.put('phys', 'lab/G/ds.h5ad', self.body, {'sha256': hashlib.sha256(self.body).hexdigest()})
        self.s3.put('phys', 'lab/G/ds.duckdb', b'duck')          # no sha256 metadata: computed
        self.s3.put('phys', 'lab/G/_versions/ds/1.0.0/ds.h5ad', b'old')
        self.s3.put('phys', 'lab/H/other.h5ad', b'other collection')
        self.s3.put('phys', 'lab/_catalog/manifest.json', b'{}')
        self.s3.put('phys', 'lab2/G/preexisting', b'someone else')
        self.storage = storage.from_config(self.cfg, self.store)
        self.client = storage.router(self.storage, client_factory=lambda bucket: self.s3)

    def rewire(self) -> None:
        """Re-read the config and store after index.md changed."""
        storage.forget_cached_markers()
        self.storage = storage.from_config(self.cfg, self.store)

    def move(self, target: str = 'lab2', **kwargs):
        plan = storage_ops.plan_move(self.storage, self.client, 'G', target, self.state)
        return plan, storage_ops.apply_move(plan, self.storage, self.client, self.cfg, self.state, commit=False,
                                            **kwargs)


@pytest.fixture
def world(tmp_path) -> World:
    return World(tmp_path)


def _refusal(call) -> str:
    with pytest.raises(storage_ops.OperationRefused) as caught:
        call()
    return caught.value.code


# ── move ────────────────────────────────────────────────────────────────────────


def test_move_plan_lists_the_copies_and_changes_nothing(world):
    plan = storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)
    assert (plan.source, plan.target, plan.done) == ('lab', 'lab2', False)
    assert [item.target_key for item in plan.items] == ['lab2/G/_versions/ds/1.0.0/ds.h5ad', 'lab2/G/ds.duckdb',
                                                        'lab2/G/ds.h5ad']
    assert plan.count('copy') == 3 and plan.copy_bytes == len(world.body) + 4 + 3
    assert world.s3.keys('phys', 'lab2/G/') == ['lab2/G/preexisting']
    assert 'bucket: lab' in (world.store / 'G' / 'index.md').read_text()


def test_move_copies_verifies_edits_one_line_and_records_the_old_copy(world):
    plan, result = world.move()
    assert result['copied'] == 3 and result['skipped'] == 0
    copied = world.s3.objects[('phys', 'lab2/G/ds.duckdb')]
    assert copied['body'] == b'duck' and copied['metadata']['sha256'] == hashlib.sha256(b'duck').hexdigest()
    assert world.s3.keys('phys', 'lab/G/') == ['lab/G/_versions/ds/1.0.0/ds.h5ad', 'lab/G/ds.duckdb',
                                               'lab/G/ds.h5ad']
    index = (world.store / 'G' / 'index.md').read_text()
    assert index == '---\ngroup: G\nbucket: lab2\n# keep\n---\nText.\n'
    assert storage_ops.load_moves(world.state)['G']['from'] == 'lab'
    line = json.loads((world.state / 'storage_audit.jsonl').read_text().splitlines()[-1])
    assert (line['action'], line['collection'], line['source'], line['target'], line['copied']) == \
        ('move', 'G', 'lab', 'lab2', 3)


def test_a_rerun_after_a_partial_copy_resumes_and_a_finished_move_is_a_no_op(world):
    plan = storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)
    first = plan.items[2]
    world.s3.put('phys', first.target_key, world.body, {'sha256': hashlib.sha256(world.body).hexdigest()})
    plan, result = world.move()
    assert (result['copied'], result['skipped']) == (2, 1)
    world.rewire()
    again = storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)
    assert again.done
    assert storage_ops.apply_move(again, world.storage, world.client, world.cfg, world.state)['copied'] == 0


def test_an_interrupted_move_before_the_index_edit_reruns_cleanly(world, monkeypatch):
    monkeypatch.setattr(storage_ops, 'set_collection_bucket',
                        lambda *args: (_ for _ in ()).throw(RuntimeError('crash')))
    with pytest.raises(RuntimeError):
        world.move()
    monkeypatch.undo()
    assert 'bucket: lab\n' in (world.store / 'G' / 'index.md').read_text()
    assert storage_ops.load_moves(world.state)['G']['to'] == 'lab2'
    # another target waits for drop-old; the same target resumes: everything is skipped, the edit is made
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'G', 'ext', world.state)) \
        == 'old_copy_pending'
    plan, result = world.move()
    assert result['copied'] == 0 and result['skipped'] == 3
    assert 'bucket: lab2' in (world.store / 'G' / 'index.md').read_text()


def test_a_target_object_with_other_content_is_a_conflict_unless_overwritten(world):
    world.s3.put('phys', 'lab2/G/ds.duckdb', b'different')
    plan = storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)
    assert plan.count('conflict') == 1
    with pytest.raises(storage_ops.OperationRefused, match='other content') as caught:
        storage_ops.apply_move(plan, world.storage, world.client, world.cfg, world.state, commit=False)
    assert caught.value.code == 'target_differs'
    assert world.s3.objects[('phys', 'lab2/G/ds.duckdb')]['body'] == b'different'
    storage_ops.apply_move(plan, world.storage, world.client, world.cfg, world.state, commit=False,
                           overwrite_differing=True)
    assert world.s3.objects[('phys', 'lab2/G/ds.duckdb')]['body'] == b'duck'


@pytest.mark.parametrize('target, code', [
    ('frozen', 'read_only_bucket'), ('nowhere', 'bucket_not_configured')])
def test_move_refuses_a_target_that_is_not_writable_or_not_configured(world, target, code):
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'G', target, world.state)) == code


def test_move_refuses_a_marker_that_does_not_name_this_site(world):
    world.s3.put('phys', 'lab2/_anthive_bucket.json', storage.marker_body('lab2', 'rogue'))
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)) \
        == 'marker_other_writer'
    del world.s3.objects[('phys', 'lab2/_anthive_bucket.json')]
    storage.forget_cached_markers()
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)) \
        == 'marker_missing'


def test_move_refuses_a_copied_dataset_and_a_missing_or_empty_collection(world):
    _dataset(world.store, 'G', 'copy', 'source:\n  site: elsewhere\n')
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)) \
        == 'copied_dataset'
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'Nope', 'lab2', world.state)) \
        == 'no_collection'
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, '_x', 'lab2', world.state)) \
        == 'bad_collection'
    (world.store / 'E').mkdir()
    (world.store / 'E' / 'index.md').write_text('---\ngroup: E\n---\n')
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'E', 'lab2', world.state)) \
        == 'source_empty'


def test_move_needs_force_while_a_dataset_is_shared(world):
    _dataset(world.store, 'G', 'shared', 'share_with: [anthive]\n')
    plan = storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)
    assert plan.readers == {'shared.md': ['anthive']}
    with pytest.raises(storage_ops.OperationRefused, match='shared with anthive') as caught:
        storage_ops.apply_move(plan, world.storage, world.client, world.cfg, world.state, commit=False)
    assert caught.value.code == 'readers_depend'
    assert world.s3.keys('phys', 'lab2/G/') == ['lab2/G/preexisting']
    result = storage_ops.apply_move(plan, world.storage, world.client, world.cfg, world.state, commit=False,
                                    force=True)
    assert result['copied'] == 3
    assert json.loads((world.state / 'storage_audit.jsonl').read_text().splitlines()[-1])['forced'] is True


def test_move_commits_index_md_by_path(world):
    subprocess.run(['git', '-C', str(world.store), 'init', '-q'], check=True)
    for command in (['config', 'user.email', 't@example.org'], ['config', 'user.name', 'T'], ['add', '-A'],
                    ['commit', '-qm', 'start']):
        subprocess.run(['git', '-C', str(world.store), *command], check=True)
    (world.store / 'unrelated.txt').write_text('x')
    plan = storage_ops.plan_move(world.storage, world.client, 'G', 'lab2', world.state)
    result = storage_ops.apply_move(plan, world.storage, world.client, world.cfg, world.state)
    assert result['committed'] is None
    shown = subprocess.run(['git', '-C', str(world.store), 'show', '--name-only', '--format=%s', 'HEAD'],
                           capture_output=True, text=True, check=True).stdout.split('\n')
    assert shown[0] == 'Move collection G to bucket lab2' and 'G/index.md' in shown
    assert 'unrelated.txt' not in shown


def test_the_index_edit_is_one_line_and_adds_the_line_when_missing(world):
    (world.store / 'N').mkdir()
    index = world.store / 'N' / 'index.md'
    index.write_text('---\ngroup: N\n---\nBody\n')
    storage_ops.set_collection_bucket(world.store, 'N', 'ext')
    assert index.read_text() == '---\ngroup: N\nbucket: ext\n---\nBody\n'


# ── drop-old ────────────────────────────────────────────────────────────────────


def _moved(world: World) -> None:
    world.move()
    world.rewire()


def test_drop_old_removes_only_the_old_collections_keys_and_clears_the_record(world):
    _moved(world)
    plan = storage_ops.plan_drop_old(world.storage, world.client, 'G', 'Mark', world.state)
    assert plan.problems == [] and len(plan.keys) == 3
    assert world.s3.deleted == []
    result = storage_ops.apply_drop_old(plan, world.storage, world.client, world.cfg, world.state, 'Mark')
    assert result == {'deleted': 3, 'errors': []}
    assert world.s3.keys('phys', 'lab/') == ['lab/H/other.h5ad', 'lab/_anthive_bucket.json',
                                             'lab/_catalog/manifest.json']
    assert len(world.s3.keys('phys', 'lab2/G/')) == 4
    assert storage_ops.load_moves(world.state) == {}
    line = json.loads((world.state / 'storage_audit.jsonl').read_text().splitlines()[-1])
    assert (line['action'], line['approved_by'], line['deleted']) == ('drop-old', 'Mark', 3)


def test_drop_old_refuses_when_the_new_copy_is_missing_or_differs(world):
    _moved(world)
    del world.s3.objects[('phys', 'lab2/G/ds.duckdb')]
    world.s3.put('phys', 'lab2/G/ds.h5ad', b'changed bytes')
    plan = storage_ops.plan_drop_old(world.storage, world.client, 'G', 'Mark', world.state)
    assert len(plan.problems) == 2
    with pytest.raises(storage_ops.OperationRefused) as caught:
        storage_ops.apply_drop_old(plan, world.storage, world.client, world.cfg, world.state, 'Mark')
    assert caught.value.code == 'not_verified' and world.s3.deleted == []


def test_drop_old_refusals(world):
    assert _refusal(lambda: storage_ops.plan_drop_old(world.storage, world.client, 'G', ' ', world.state)) \
        == 'no_approver'
    assert _refusal(lambda: storage_ops.plan_drop_old(world.storage, world.client, 'G', 'Mark', world.state)) \
        == 'no_old_copy'
    _moved(world)
    storage_ops.save_moves(world.state, {'G': {'from': 'lab', 'to': 'ext', 'date': 'x'}})
    assert _refusal(lambda: storage_ops.plan_drop_old(world.storage, world.client, 'G', 'Mark', world.state)) \
        == 'record_stale'
    storage_ops.save_moves(world.state, {'G': {'from': 'frozen', 'to': 'lab2', 'date': 'x'}})
    assert _refusal(lambda: storage_ops.plan_drop_old(world.storage, world.client, 'G', 'Mark', world.state)) \
        == 'read_only_bucket'


def test_drop_old_needs_force_while_a_dataset_is_shared(world):
    _dataset(world.store, 'G', 'shared', 'share_with: [anthive]\n')
    world.move(force=True)
    world.rewire()
    plan = storage_ops.plan_drop_old(world.storage, world.client, 'G', 'Mark', world.state)
    assert plan.readers
    with pytest.raises(storage_ops.OperationRefused) as caught:
        storage_ops.apply_drop_old(plan, world.storage, world.client, world.cfg, world.state, 'Mark')
    assert caught.value.code == 'readers_depend' and world.s3.deleted == []
    assert storage_ops.apply_drop_old(plan, world.storage, world.client, world.cfg, world.state, 'Mark',
                                      force=True)['deleted'] == 3


def test_a_second_move_waits_for_drop_old(world):
    _moved(world)
    assert _refusal(lambda: storage_ops.plan_move(world.storage, world.client, 'G', 'ext', world.state)) \
        == 'old_copy_pending'


# ── drop-collection ─────────────────────────────────────────────────────────────


def test_drop_collection_refuses_while_the_folder_is_in_the_store_with_this_bucket(world):
    assert _refusal(lambda: storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab', 'Mark')) \
        == 'collection_in_store'
    assert world.s3.deleted == []


def test_drop_collection_names_what_keeps_the_collection_in_the_store(world):
    with pytest.raises(storage_ops.OperationRefused) as caught:
        storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab', 'Mark')
    assert 'index.md' in str(caught.value) and "'lab'" in str(caught.value)


def test_drop_collection_ignores_git_ignored_data_files_left_after_git_rm(world):
    for document in (world.store / 'G').rglob('*.md'):
        document.unlink()
    (world.store / 'G' / 'ds.h5ad').write_bytes(b'ignored by git, still on disk')
    plan = storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab', 'Mark')
    assert len(plan.keys) == 3


def test_drop_collection_refuses_while_only_a_dataset_md_is_left(world):
    (world.store / 'G' / 'index.md').unlink()
    (world.store / 'G' / 'ds.md').write_text('---\nid: ds\n---\n')
    with pytest.raises(storage_ops.OperationRefused) as caught:
        storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab', 'Mark')
    assert '1 dataset .md file(s)' in str(caught.value) and 'index.md' not in str(caught.value)


@pytest.mark.parametrize('bucket, code', [('frozen', 'read_only_bucket'), ('nowhere', 'bucket_not_configured')])
def test_drop_collection_refuses_a_read_only_or_unknown_bucket(world, bucket, code):
    assert _refusal(lambda: storage_ops.plan_drop_collection(world.storage, world.client, 'Gone', bucket, 'Mark')) \
        == code


def test_drop_collection_refuses_a_foreign_marker_no_approver_and_a_bad_name(world):
    world.s3.put('phys', 'lab2/_anthive_bucket.json', storage.marker_body('lab2', 'rogue'))
    assert _refusal(lambda: storage_ops.plan_drop_collection(world.storage, world.client, 'Gone', 'lab2', 'Mark')) \
        == 'marker_other_writer'
    assert _refusal(lambda: storage_ops.plan_drop_collection(world.storage, world.client, 'Gone', 'lab', '')) \
        == 'no_approver'
    assert _refusal(lambda: storage_ops.plan_drop_collection(world.storage, world.client, '_catalog', 'lab', 'M')) \
        == 'bad_collection'


def test_drop_collection_deletes_exactly_the_collections_keys_of_a_removed_collection(world):
    world.s3.put('phys', 'lab/G2/other.h5ad', b'sibling with a common name prefix')
    gone = world.store / 'G'
    for path in sorted(gone.rglob('*'), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    gone.rmdir()
    plan = storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab', 'Mark')
    assert len(plan.keys) == 3 and plan.total_bytes == len(world.body) + 4 + 3
    assert world.s3.deleted == []                                       # the plan deletes nothing
    result = storage_ops.apply_drop_collection(plan, world.storage, world.client, world.cfg, world.state, 'Mark')
    assert result['deleted'] == 3 and result['errors'] == []
    assert world.s3.keys('phys', 'lab/') == ['lab/G2/other.h5ad', 'lab/H/other.h5ad', 'lab/_anthive_bucket.json',
                                             'lab/_catalog/manifest.json']
    assert world.s3.keys('phys', 'lab2/') == ['lab2/G/preexisting', 'lab2/_anthive_bucket.json']
    line = json.loads((world.state / 'storage_audit.jsonl').read_text().splitlines()[-1])
    assert (line['action'], line['collection'], line['bucket'], line['approved_by'], line['deleted']) == \
        ('drop-collection', 'G', 'lab', 'Mark', 3)


def test_drop_collection_of_a_leftover_copy_while_the_collection_lives_elsewhere(world):
    _moved(world)                       # G is in lab2 now; lab still holds the old copy
    plan = storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab', 'Mark')
    assert len(plan.keys) == 3
    assert _refusal(lambda: storage_ops.plan_drop_collection(world.storage, world.client, 'G', 'lab2', 'Mark')) \
        == 'collection_in_store'
    storage_ops.apply_drop_collection(plan, world.storage, world.client, world.cfg, world.state, 'Mark')
    assert storage_ops.load_moves(world.state) == {}
    assert len(world.s3.keys('phys', 'lab2/G/')) == 4


def test_the_gate_still_refuses_a_collection_it_was_not_told_about(world):
    gate = s3_gate.S3Gate.for_config(world.client, 'phys', world.cfg, store=world.store)
    with pytest.raises(s3_gate.GateRefused) as caught:
        gate.check_delete('lab/Gone/ds.h5ad')
    assert caught.value.reason_code == 'no_collection'
    explicit = s3_gate.S3Gate.for_config(world.client, 'phys', world.cfg, store=world.store,
                                         explicit_collections={'Gone': 'lab'})
    explicit.check_delete('lab/Gone/ds.h5ad')
    with pytest.raises(s3_gate.GateRefused) as caught:
        explicit.check_delete('lab2/Gone/ds.h5ad')             # another bucket than the one named
    assert caught.value.reason_code == 'other_bucket'
    with pytest.raises(s3_gate.GateRefused) as caught:
        explicit.check_delete('lab/Other/ds.h5ad')             # another collection
    assert caught.value.reason_code == 'no_collection'


# ── holds ───────────────────────────────────────────────────────────────────────


def _holds_store(tmp_path: Path) -> Path:
    store = tmp_path / 'hstore'
    for group, bucket in (('Open', 'o'), ('Priv', 'r'), ('Any', 'a')):
        (store / group).mkdir(parents=True)
        (store / group / 'index.md').write_text(f'---\ngroup: {group}\nbucket: {bucket}\n---\n')
        (store / group / 'ds.md').write_text('---\nid: ds\n---\n')
        (store / group / 'ds.h5ad').write_bytes(b'')
    return store


def _mus(store: Path, group: str, agreement: str, access: str) -> None:
    (store / group / 'ds.h5ad.mus').write_text(f'agreement={agreement}\naccess={access}\n')


@pytest.mark.parametrize('group, agreement, access, expected', [
    ('Open', 'synapse', 'internal', ['restricted_in_open_bucket']),
    ('Open', 'cc_by', 'internal', []),
    ('Priv', 'synapse', 'public', ['public_in_restricted_bucket']),
    ('Priv', 'synapse', 'internal', []),
    ('Any', 'synapse', 'public', []),
])
def test_holds_findings(tmp_path, group, agreement, access, expected):
    store = _holds_store(tmp_path)
    _mus(store, group, agreement, access)
    found = storage_holds.holds_findings(store, 'a', {'o': 'open', 'r': 'restricted', 'a': 'any'},
                                         agreements={'cc_by': 'open', 'synapse': 'restricted'})
    assert [finding.code for finding in found] == expected
    assert all(finding.collection == group for finding in found)


def test_holds_findings_skip_unchecked_buckets_and_unreadable_terms(tmp_path):
    store = _holds_store(tmp_path)
    assert storage_holds.holds_findings(store, 'a', {'o': 'any'}) == []
    assert storage_holds.holds_findings(store, 'a', {'o': 'open'}, agreements={'synapse': 'restricted'}) == []


# ── the command line ────────────────────────────────────────────────────────────


@pytest.fixture
def tool(world, monkeypatch):
    loader = importlib.machinery.SourceFileLoader('ant_storage_ops_test', str(REPO / 'bin/ops/ant-storage'))
    spec = importlib.util.spec_from_loader('ant_storage_ops_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    path = world.tmp / 'anthive.yaml'
    path.write_text(yaml.safe_dump(world.cfg))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))
    monkeypatch.setattr(module, '_client', lambda site_storage, probing=False: world.client)
    return module


def test_cli_move_is_a_dry_run_unless_apply(tool, world, capsys):
    assert tool.main(['move', 'G', '--to', 'lab2']) == 0
    out = capsys.readouterr().out
    assert '3 object(s) to copy' in out and 'dry run' in out
    assert world.s3.keys('phys', 'lab2/G/') == ['lab2/G/preexisting']
    assert tool.main(['move', 'G', '--to', 'lab2', '--apply', '--no-commit']) == 0
    assert 'bucket: lab2' in (world.store / 'G' / 'index.md').read_text()
    assert tool.main(['move', 'G', '--to', 'lab2']) == 0 and 'already' in capsys.readouterr().out


def test_cli_move_prints_the_refusal_and_needs_force_for_readers(tool, world, capsys):
    assert tool.main(['move', 'G', '--to', 'frozen', '--apply']) == 1
    assert 'mode ro' in capsys.readouterr().err
    _dataset(world.store, 'G', 'shared', 'share_with: [anthive]\n')
    assert tool.main(['move', 'G', '--to', 'lab2']) == 0
    assert 'WARNING' in capsys.readouterr().out
    assert tool.main(['move', 'G', '--to', 'lab2', '--apply', '--no-commit']) == 1
    assert 'Use --force' in capsys.readouterr().err
    assert tool.main(['move', 'G', '--to', 'lab2', '--apply', '--no-commit', '--force']) == 0


def test_cli_drop_old_and_drop_collection_dry_run_and_apply(tool, world, capsys):
    assert tool.main(['move', 'G', '--to', 'lab2', '--apply', '--no-commit']) == 0
    capsys.readouterr()
    assert tool.main(['drop-old', 'G', '--approved-by', 'Mark']) == 0
    assert 'dry run' in capsys.readouterr().out and world.s3.deleted == []
    assert tool.main(['drop-collection', 'G', '--bucket', 'lab', '--approved-by', 'Mark']) == 0
    assert 'dry run' in capsys.readouterr().out and world.s3.deleted == []
    assert tool.main(['drop-old', 'G', '--approved-by', 'Mark', '--apply']) == 0
    assert 'deleted 3 object(s)' in capsys.readouterr().out
    assert tool.main(['drop-old', 'G', '--approved-by', 'Mark']) == 1
    assert 'nothing to drop' in capsys.readouterr().err
    assert tool.main(['drop-collection', 'G', '--bucket', 'lab2', '--approved-by', 'Mark', '--apply']) == 1
    assert 'still in the store' in capsys.readouterr().err


def test_cli_requires_an_approver(tool):
    with pytest.raises(SystemExit):
        tool.main(['drop-old', 'G'])
    with pytest.raises(SystemExit):
        tool.main(['drop-collection', 'G', '--bucket', 'lab'])


def test_cli_check_warns_about_holds(tool, world, capsys):
    world.cfg['storage']['buckets']['lab']['holds'] = 'open'
    (world.store / 'G' / 'ds.h5ad').write_bytes(b'')
    (world.store / 'G' / 'ds.h5ad.mus').write_text('agreement=synapse\naccess=internal\n')
    (world.tmp / 'anthive.yaml').write_text(yaml.safe_dump(world.cfg))
    tool.main(['check'])
    assert '[restricted_in_open_bucket]' in capsys.readouterr().out


def test_cli_on_a_site_without_buckets(tool, world, monkeypatch, capsys):
    (world.tmp / 'anthive.yaml').write_text(yaml.safe_dump({'h5adstore': str(world.store),
                                                            'state_dir': str(world.state)}))
    assert tool.main(['move', 'G', '--to', 'lab2']) == 2
    assert 'no bucket' in capsys.readouterr().err
