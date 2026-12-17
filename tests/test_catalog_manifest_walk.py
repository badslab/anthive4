"""The S3 catalog manifest lists exactly the datasets of the catalog walk, inactive ones marked (GitLab #90)."""
from __future__ import annotations

from catalog_manifest import build_manifest


def _md(path, body='title: t\n'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'---\n{body}---\n')


def test_manifest_skips_static_documents_artefact_records_and_underscore_folders(tmp_path):
    group = tmp_path / 'Smith2024'
    _md(group / 'index.md', 'group_id: S24\ngroup: Smith2024\n')
    _md(group / 'microglia.md', 'id: MIC\ntitle: Microglia\n')
    _md(group / 'old.md', 'id: OLD\n')
    (group / 'old.inactive').write_text('')
    _md(group / 'static' / 'microglia.h5ad.md', 'title: a document\n')
    _md(group / 'static' / 'artefacts' / 'MIC' / 'table' / 'de-run' / 'artefact.md', 'id: ART\n')
    _md(group / '_staging' / 'draft.md', 'id: DRF\n')
    _md(tmp_path / 'README_store.md', 'title: store root document\n')
    manifest = build_manifest(tmp_path)
    assert set(manifest['data_projects']) == {'Smith2024'}
    project = manifest['data_projects']['Smith2024']
    assert project['group_id'] == 'S24'
    assert sorted(project['datasets']) == ['MIC', 'OLD']
    assert project['datasets']['OLD']['inactive'] is True
    assert project['datasets']['MIC'] == {'basename': 'microglia.h5ad', 'title': 'Microglia', 'inactive': False}
