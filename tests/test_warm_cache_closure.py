"""The facet cache key covers the code the facet build imports, not all of lib/ (GitLab #114)."""
import shutil

import warm_cache


def test_the_closure_holds_the_facet_code_and_its_yaml_but_not_unrelated_modules():
    names = {path.name for path in warm_cache.cache_closure()}
    assert {'facet_results.py', 'facet_module_results.py', 'warm_cache.py', 'facet_rules.py', 'replication.py',
            'celltype_groups.yaml', 'obscol_tags_vocab.yaml'} <= names
    assert not {'analytics.py', 'ingest_pipeline.py', 'plotting.py'} & names


def test_a_change_outside_the_closure_keeps_the_key_and_one_inside_changes_it(tmp_path, monkeypatch):
    lib = tmp_path / 'lib'
    shutil.copytree(warm_cache.LIB_DIR, lib, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    monkeypatch.setattr(warm_cache, 'LIB_DIR', lib)

    def key():
        warm_cache.code_version.cache_clear()
        return warm_cache.code_version()

    before = key()
    (lib / 'analytics.py').write_text((lib / 'analytics.py').read_text() + '\n# unrelated change\n')
    assert key() == before
    (lib / 'replication.py').write_text((lib / 'replication.py').read_text() + '\n# facet change\n')
    assert key() != before
    warm_cache.code_version.cache_clear()


def test_a_missing_root_falls_back_to_all_of_lib():
    assert len(warm_cache.cache_closure(('no_such_module',))) > 50
