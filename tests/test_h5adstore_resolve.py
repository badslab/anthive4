"""find_h5ad resolves ids the way ant-serve's catalog serves them (GitLab #24)."""
from pathlib import Path

from h5adstore import find_h5ad, iter_catalog_entries
from md_check import generate_file_id


def _md(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _store(root: Path) -> None:
    _md(root / 'Smith2025' / 'index.md', '---\ngroup: Smith2025\ngroup_id: S25\n---\n')
    _md(root / 'Smith2025' / 'withid.md', '---\nid: WID\n---\n')
    _md(root / 'Smith2025' / 'no_explicit_id.md', '---\ntitle: x\n---\n')       # served under a generated id
    _md(root / 'Smith2025' / 'static' / 'paper.h5ad.md', '---\nid: DOC\n---\n')  # a document, not a dataset
    _md(root / '_staging' / 'index.md', '---\ngroup_id: STG\n---\n')
    _md(root / '_staging' / 'staged.md', '---\nid: STD\n---\n')
    _md(root / 'CONVENTIONS.md', '---\nid: CON\n---\n')
    _md(root / 'Smith2025' / 'retired.md', '---\nid: RET\n---\n')
    (root / 'Smith2025' / 'retired.inactive').write_text('')


def test_generated_ids_resolve_and_documents_do_not(tmp_path):
    _store(tmp_path)
    generated = f"S25/{generate_file_id('no_explicit_id')}"
    entry = find_h5ad(tmp_path, generated)
    assert entry is not None and entry.md_path.name == 'no_explicit_id.md'
    assert find_h5ad(tmp_path, 'S25/WID').md_path.name == 'withid.md'
    assert find_h5ad(tmp_path, 'Smith2025/withid').db_id == 'S25/WID'
    assert find_h5ad(tmp_path, 'S25/DOC') is None
    assert find_h5ad(tmp_path, 'STG/STD') is None
    assert find_h5ad(tmp_path, 'S25/RET') is not None          # inactive datasets still resolve


def test_catalog_entries_match_the_served_catalog(tmp_path):
    _store(tmp_path)
    served = sorted(entry.db_id for entry in iter_catalog_entries(tmp_path))
    assert served == sorted(['S25/WID', f"S25/{generate_file_id('no_explicit_id')}"])
