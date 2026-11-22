"""The score-column index is cached per process, keyed by the sidecar's identity (GitLab #111)."""
import os

import duckdb

import anthive_db


def _sidecar(path, modules):
    connection = duckdb.connect()
    values = ', '.join(f"('scanpy', 'Cat', '{module}')" for module in modules)
    connection.execute(f"COPY (SELECT * FROM (VALUES {values}) t(source, catalog, module)) TO '{path}' (FORMAT PARQUET)")
    connection.close()


def test_a_second_instance_reuses_the_index_and_a_rewrite_refreshes_it(tmp_path, monkeypatch):
    monkeypatch.setattr(anthive_db, '_SCORE_INDEX_CACHE', anthive_db.collections.OrderedDict())
    db_path = tmp_path / 'x.duckdb'
    duckdb.connect(str(db_path)).close()
    sidecar = tmp_path / 'x.scores.parquet'
    _sidecar(sidecar, ['A', 'B'])
    first = anthive_db.AnthiveDB(db_path)._load_score_index()
    assert len(first) == 2

    second = anthive_db.AnthiveDB(db_path)
    queries = []
    real = second.connect()

    class Spy:
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, *args, **kwargs):
            queries.append(args[0])
            return real.execute(*args, **kwargs)

    monkeypatch.setattr(anthive_db.AnthiveDB, '_conn', property(lambda self: Spy()))
    assert second._load_score_index() == first and not queries
    monkeypatch.undo()
    monkeypatch.setattr(anthive_db, '_SCORE_INDEX_CACHE', anthive_db.collections.OrderedDict())
    second._load_score_index().clear()                       # a caller's change never reaches the cache
    assert len(anthive_db.AnthiveDB(db_path)._load_score_index()) == 2

    _sidecar(sidecar, ['A', 'B', 'C'])
    os.utime(sidecar, ns=(1, 1))
    assert len(anthive_db.AnthiveDB(db_path)._load_score_index()) == 3
    assert [key for key in anthive_db._SCORE_INDEX_CACHE if key[0] == str(sidecar)] == \
        [next(key for key in anthive_db._SCORE_INDEX_CACHE if key[0] == str(sidecar))]
