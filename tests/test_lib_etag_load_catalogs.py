"""Direct tests of three small lib modules that were only covered through their callers (GitLab #92).

- ``s3_etag``: the proof that an S3 object holds a local file's bytes (single-part MD5, multipart
  ``md5(concat(part md5s))-N``, the part sizes uploaders use).
- ``host_load``: the gate background jobs use before starting a unit of work.
- ``catalogs``: the starCAT catalog reader behind ``/catalogs`` and the gene set bridge.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import catalogs
import host_load
import s3_etag

MIB = 1024 * 1024


# ── s3_etag ─────────────────────────────────────────────────────────────

def _expected_multipart(data: bytes, part_size: int) -> str:
    parts = [data[start:start + part_size] for start in range(0, len(data), part_size)] or [b'']
    joined = b''.join(hashlib.md5(part).digest() for part in parts)  # noqa: S324 - S3 ETag
    return hashlib.md5(joined).hexdigest() + f'-{len(parts)}'  # noqa: S324


def test_md5_file_is_the_md5_of_the_content(tmp_path):
    path = tmp_path / 'x.bin'
    data = b'anthive' * 400_000  # more than one 1 MiB read
    path.write_bytes(data)
    assert s3_etag.md5_file(path) == hashlib.md5(data).hexdigest()  # noqa: S324


def test_a_quoted_single_part_etag_matches_its_file(tmp_path):
    path = tmp_path / 'x.bin'
    path.write_bytes(b'hello')
    etag = hashlib.md5(b'hello').hexdigest()  # noqa: S324
    assert s3_etag.etag_matches_file(f'"{etag}"', path)
    assert s3_etag.etag_matches_file(etag, path)
    path.write_bytes(b'hellO')
    assert not s3_etag.etag_matches_file(f'"{etag}"', path)


def test_multipart_etag_is_the_md5_of_the_part_md5s_with_the_part_count(tmp_path):
    path = tmp_path / 'x.bin'
    data = bytes(range(256)) * 41  # 10,496 bytes
    path.write_bytes(data)
    for part_size in (1000, 4096, 10_496, 20_000):
        assert s3_etag.multipart_etag(path, part_size) == _expected_multipart(data, part_size)


def test_multipart_etag_of_an_empty_file_has_one_part(tmp_path):
    path = tmp_path / 'empty.bin'
    path.write_bytes(b'')
    empty_part = hashlib.md5(b'').digest()  # noqa: S324
    assert s3_etag.multipart_etag(path, 8 * MIB) == hashlib.md5(empty_part).hexdigest() + '-1'  # noqa: S324


def test_a_multipart_etag_of_a_common_part_size_matches_and_a_wrong_count_does_not(tmp_path):
    path = tmp_path / 'x.bin'
    data = (b'0123456789abcdef' * (MIB // 16)) * 5 + b'tail'  # 5 MiB + 4 bytes: two 5 MiB parts
    path.write_bytes(data)
    etag = _expected_multipart(data, 5 * MIB)
    assert etag.endswith('-2')
    assert s3_etag.etag_matches_file(f'"{etag}"', path)
    digest = etag.rsplit('-', 1)[0]
    assert not s3_etag.etag_matches_file(f'{digest}-3', path)
    # One changed byte in the second part breaks the match.
    path.write_bytes(data[:-1] + b'X')
    assert not s3_etag.etag_matches_file(etag, path)


def test_a_malformed_part_count_is_no_match_not_an_error(tmp_path):
    path = tmp_path / 'x.bin'
    path.write_bytes(b'abc')
    assert s3_etag.etag_matches_file('"0123456789abcdef-parts"', path) is False


def test_candidate_part_sizes_fit_in_ten_thousand_parts_and_double_like_boto3():
    size = 100 * 1024 * MIB  # 100 GiB
    sizes = s3_etag.candidate_part_sizes(size)
    assert sizes == sorted(set(sizes))
    assert all(-(-size // part) <= s3_etag.MAX_PARTS for part in sizes)
    # 5 MiB gives 20,480 parts: doubled twice to 20 MiB (10 MiB still gives 10,240 parts).
    assert 20 * MIB in sizes and 5 * MIB not in sizes and 10 * MIB not in sizes
    # 8 MiB gives 12,800 parts: doubled once.
    assert 16 * MIB in sizes and 8 * MIB not in sizes
    # The uploader that grows the part to the minimum that fits: ceil(size / 10000) rounded up to a MiB.
    assert 11 * MIB in sizes
    # 60 GiB: 5 MiB gives 12,288 parts, one doubling to 10 MiB is enough.
    assert 10 * MIB in s3_etag.candidate_part_sizes(60 * 1024 * MIB)


def test_candidate_part_sizes_of_a_small_file_are_the_configured_ones():
    sizes = s3_etag.candidate_part_sizes(50 * MIB)
    for size_mb in s3_etag.MULTIPART_PART_SIZES_MB:
        assert size_mb * MIB in sizes
    assert 1 * MIB in sizes  # ceil(50 MiB / 10000) rounded up to a whole MiB


# ── host_load ───────────────────────────────────────────────────────────

@pytest.fixture
def fake_proc(tmp_path, monkeypatch):
    """Point host_load's ``/proc`` reads at files in tmp_path."""
    files = {'/proc/loadavg': tmp_path / 'loadavg', '/proc/meminfo': tmp_path / 'meminfo'}
    monkeypatch.setattr(host_load, 'Path', lambda name: files.get(str(name), Path(name)))
    return files


def test_load_average_reads_the_first_field_of_proc_loadavg(fake_proc):
    fake_proc['/proc/loadavg'].write_text('3.25 2.00 1.00 2/400 12345\n')
    assert host_load.load_average() == 3.25


def test_mem_available_reads_memavailable_in_gb(fake_proc):
    fake_proc['/proc/meminfo'].write_text(
        'MemTotal:       67108864 kB\nMemFree:         1048576 kB\nMemAvailable:   16777216 kB\n')
    assert host_load.mem_available_gb() == 16.0


def test_mem_available_without_proc_is_no_gate(fake_proc):
    assert host_load.mem_available_gb() == float('inf')
    fake_proc['/proc/meminfo'].write_text('MemTotal: 1 kB\n')
    assert host_load.mem_available_gb() == float('inf')


def _host(monkeypatch, load, free_gb):
    monkeypatch.setattr(host_load, 'load_average', lambda: load)
    monkeypatch.setattr(host_load, 'mem_available_gb', lambda: free_gb)


def test_busy_reason_subtracts_the_callers_own_load(monkeypatch):
    _host(monkeypatch, 5.0, 64.0)
    assert host_load.busy_reason(4.0, 8.0, own_load=3.0) is None
    assert host_load.busy_reason(4.0, 8.0) == 'load 5.0 is above 4'


def test_busy_reason_limits_are_inclusive(monkeypatch):
    _host(monkeypatch, 4.0, 8.0)
    assert host_load.busy_reason(4.0, 8.0) is None


def test_busy_reason_reports_low_memory(monkeypatch):
    _host(monkeypatch, 0.5, 2.4)
    assert host_load.busy_reason(4.0, 8.0) == 'free memory 2 GB is below 8 GB'


def test_disk_free_bytes_is_the_free_space_of_the_file_system(tmp_path):
    import shutil
    assert abs(host_load.disk_free_bytes(tmp_path) - shutil.disk_usage(tmp_path).free) < 64 * MIB


# ── catalogs ────────────────────────────────────────────────────────────

@pytest.fixture
def starcat_root(tmp_path):
    root = tmp_path / 'starcatstore'
    catalog_dir = root / 'microglia' / 'catalog'
    catalog_dir.mkdir(parents=True)
    (catalog_dir / 'TEST.V1.0.tsv').write_text(
        'program\tGENE_A\tGENE_B\tGENE_C\tGENE_D\n'
        'Microglia_DAM\t0.5\t0\t-2.0\t1.0\n'
        'Custom_Program\t0\t0.25\t0\t0\n'
        '\n')
    # Sorted before the reference TSV: the reader must skip it.
    (catalog_dir / 'TEST.V1.0.naming.tsv').write_text(
        'name\told\trationale\n'
        'Microglia_DAM\tP1\tdisease associated\n'
        'short\trow\n')
    (catalog_dir / 'TEST.V1.0.top_genes.tsv').write_text('program\tgene\nMicroglia_DAM\tGENE_C\n')
    (catalog_dir / 'TEST.V1.0.scores.yaml').write_text(
        'scores:\n'
        '  continuous:\n'
        '    - {name: DAM_sum, columns: [Microglia_DAM, Custom_Program]}\n'
        '    - {name: DAM_weighted, columns: [Microglia_DAM], weights: [2.0], normalization: raw}\n'
        '  discrete:\n'
        '    - {name: DAM_pos, columns: [Microglia_DAM], threshold: 0.3}\n'
        '    - {name: State, file: state.py}\n')
    (root / 'not_a_catalog').mkdir()
    (root / 'stray_file.txt').write_text('x')
    catalogs._cached_starcat_catalogs.cache_clear()
    yield root
    catalogs._cached_starcat_catalogs.cache_clear()


def _empty_geneset_registry():
    return SimpleNamespace(list_experiments=lambda: [], list_genesets=lambda **_: [])


def test_starcat_catalog_reads_programs_from_the_reference_tsv(starcat_root):
    registry = catalogs.build_registry(_empty_geneset_registry(), starcat_root)
    assert list(registry) == [('starcat', 'TEST_V1_0')]
    catalog = registry[('starcat', 'TEST_V1_0')]
    assert catalog.name == 'TEST.V1.0'
    assert catalog.n_genes == 4
    assert catalog.metadata['ref_tsv'].endswith('TEST.V1.0.tsv')
    assert [module.name for module in catalog.modules] == ['Microglia_DAM', 'Custom_Program']
    dam = catalog.get_module('Microglia_DAM')
    assert dam.group == 'states'
    assert dam.description == 'disease associated'
    custom = catalog.get_module('Custom_Program')
    assert custom.group == '' and custom.description == ''
    assert catalog.get_module('missing') is None


def test_starcat_weights_drop_zeros_and_top_genes_rank_by_absolute_weight(starcat_root):
    catalog = catalogs.build_registry(_empty_geneset_registry(), starcat_root)[('starcat', 'TEST_V1_0')]
    dam = catalog.get_module('Microglia_DAM')
    assert dam.weights() == {'GENE_A': 0.5, 'GENE_C': -2.0, 'GENE_D': 1.0}
    assert dam.top_genes(2) == [('GENE_C', -2.0), ('GENE_D', 1.0)]
    assert sorted(dam.genes()) == ['GENE_A', 'GENE_C', 'GENE_D']
    assert dam.to_summary()['has_weights'] is True


def test_starcat_weights_load_lazily_once(starcat_root, monkeypatch):
    reads = []
    real = catalogs._load_starcat_weights

    def counting(path, name):
        reads.append(name)
        return real(path, name)

    monkeypatch.setattr(catalogs, '_load_starcat_weights', counting)
    catalog = catalogs.build_registry(_empty_geneset_registry(), starcat_root)[('starcat', 'TEST_V1_0')]
    assert reads == []
    module = catalog.get_module('Custom_Program')
    assert module.weights() == {'GENE_B': 0.25}
    module.weights()
    module.top_genes()
    assert reads == ['Custom_Program']


def test_starcat_weights_of_an_unknown_program_raise(starcat_root):
    with pytest.raises(KeyError):
        catalogs._load_starcat_weights(starcat_root / 'microglia' / 'catalog' / 'TEST.V1.0.tsv', 'nope')


def test_starcat_score_recipes(starcat_root):
    catalog = catalogs.build_registry(_empty_geneset_registry(), starcat_root)[('starcat', 'TEST_V1_0')]
    recipes = {recipe.name: recipe for recipe in catalog.scores}
    assert recipes['DAM_sum'].kind == 'continuous'
    assert recipes['DAM_sum'].weights == [1.0, 1.0]
    assert recipes['DAM_sum'].normalization == 'normalized'
    assert recipes['DAM_weighted'].weights == [2.0]
    assert recipes['DAM_weighted'].normalization == 'raw'
    assert recipes['DAM_pos'].kind == 'discrete' and recipes['DAM_pos'].threshold == 0.3
    assert recipes['State'].kind == 'multinomial' and recipes['State'].file == 'state.py'
    assert catalog.to_summary()['n_scores'] == 4


def test_a_missing_starcat_root_gives_no_catalogs(tmp_path):
    catalogs._cached_starcat_catalogs.cache_clear()
    assert catalogs.build_registry(_empty_geneset_registry(), tmp_path / 'absent') == {}
    catalogs._cached_starcat_catalogs.cache_clear()


def test_geneset_experiments_become_catalogs_with_only_their_own_sets():
    wgcna = SimpleNamespace(experiment_id='Study/WGCNA', study='Study', method='WGCNA', organism='human',
                            parent_dataset='Group/file', metadata={}, body='\nFirst line\nmore\n')
    other = SimpleNamespace(experiment_id='Study/WGCNA_v2', study='Study', method='WGCNA', organism='human',
                            parent_dataset=None, metadata={'name': 'Second run'}, body='')
    empty = SimpleNamespace(experiment_id='Study/Empty', study='Study', method='Empty', organism='mouse',
                            parent_dataset=None, metadata={}, body='')

    def geneset(name, experiment, genes):
        return SimpleNamespace(name=name, experiment=experiment, metadata={'description': f'{name} set'},
                               n_genes=len(genes), genes=genes)

    sets = [geneset('M1', wgcna, ['A', 'B']), geneset('M2', wgcna, ['C']), geneset('X1', other, ['D'])]
    registry = SimpleNamespace(
        list_experiments=lambda: [wgcna, other, empty],
        list_genesets=lambda study, method: [g for g in sets
                                             if g.experiment.study == study and g.experiment.method == method])
    result = catalogs._load_geneset_catalogs(registry)
    assert [catalog.catalog_id for catalog in result] == ['Study/WGCNA', 'Study/WGCNA_v2']
    first, second = result
    assert [module.name for module in first.modules] == ['M1', 'M2']
    assert first.n_genes == 3
    assert first.name == 'Study / WGCNA'
    assert first.description == 'First line'
    assert second.description == 'Second run'
    module = first.get_module('M1')
    assert module.weights() is None
    assert module.genes() == ['A', 'B']
    assert module.top_genes(1) == [('A', None)]
    assert module.to_summary()['has_weights'] is False
