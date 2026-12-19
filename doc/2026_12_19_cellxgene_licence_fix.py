"""Set license CC-BY-4.0 on every CellxGene dataset, open the ones CellxGene publishes, fix the Clarence2025 DOI.

Decision Mark Fiers 2026-12-19 ("go for all"), after checking CellxGene's Data Submission Policy
(https://cellxgene.cziscience.com/docs/032__Contribute%20and%20Publish%20Data): publicly published data is
CC-BY 4.0, no other licence offered. Each changed dataset gets a caveat and a PATCH bump. Dry run unless --write.
Usage: apply_cxg_licence.py ANTHIVE4_ROOT [--write]
"""
import datetime, sys
from pathlib import Path
root = Path(sys.argv[1]); write = '--write' in sys.argv
sys.path.insert(0, str(root / 'lib'))
import h5adstore, md_edit, metadata, mus  # noqa: E402
import importlib.machinery, importlib.util  # reuse set_sidecar_keys from the committed backfill tool
loader = importlib.machinery.SourceFileLoader('backfill', str(root / 'bin/meta/ant-status-backfill'))
spec = importlib.util.spec_from_loader('backfill', loader); backfill = importlib.util.module_from_spec(spec); loader.exec_module(backfill)
store = (root / 'data/h5adstore').resolve()
today = datetime.date.today().isoformat()
POLICY = 'https://cellxgene.cziscience.com/docs/032__Contribute%20and%20Publish%20Data'
changed = 0
for entry in h5adstore.iter_catalog_entries(store, include_inactive=True):
    ann = mus.resolve_annotation(entry.h5ad_path, root=store)
    if backfill._text(ann.get('agreement')) != 'cellxgene':
        continue
    updates, reasons = {}, []
    if backfill._text(ann.get('license')) != 'CC-BY-4.0':
        updates['license'] = 'CC-BY-4.0'
        reasons.append('CellxGene publishes all public data under CC BY 4.0 (its Data Submission Policy, ' + POLICY + ')')
    if backfill._text(ann.get('access')) != 'public':
        updates['access'] = 'public'
        reasons.append('the collection is public on CellxGene Discover under CC BY 4.0, no ROSMAP-joined columns; '
                       'it was private only through the 2026-04-27 blanket access=internal (decision Mark Fiers 2026-12-19)')
    if entry.db_id == 'C25/PNR' and backfill._text(ann.get('doi')) != '10.1038/s41588-025-02083-8':
        updates['doi'] = '10.1038/s41588-025-02083-8'
        reasons.append('the sidecar DOI 10.1126/science.adn8531 belonged to another paper; Clarence et al. 2025 Nat Genet is '
                       '10.1038/s41588-025-02083-8, as in index.md and CellxGene collection f406a653')
    if not updates:
        continue
    changes = [f'{key} {backfill._text(ann.get(key)) or "(unset)"} -> {value}' for key, value in updates.items()]
    message = 'Licence and access checked against CellxGene 2026-12-19 (' + '; '.join(changes) + '). ' + ' '.join(r[0].upper() + r[1:] + '.' for r in reasons)
    sidecar = entry.md_path.parent / (entry.stem + '.h5ad.mus')
    new_sidecar = backfill.set_sidecar_keys(sidecar.read_text(), updates)
    new_md = md_edit.apply_edits(entry.md_path.read_text(), [
        md_edit.append_top('caveats', {'level': 'low', 'kind': 'note', 'scope': 'object', 'obs_flag': None,
                                       'message': message, 'detected_at': today,
                                       'detected_by': 'CellxGene licence check 2026-12-19', 'topic': 'dataset_status'}),
        md_edit.bump_version(['CellxGene licence check: ' + '; '.join(changes) + '.', 'Caveat: licence, access and evidence.'], today)])
    print(f'{entry.db_id}: ' + '; '.join(changes))
    changed += 1
    if write:
        metadata.atomic_write_text(sidecar, new_sidecar)
        metadata.atomic_write_text(entry.md_path, new_md)
        check = mus.resolve_annotation(entry.h5ad_path, root=store)
        wrong = {key: backfill._text(check.get(key)) for key, value in updates.items() if backfill._text(check.get(key)) != value}
        if wrong:
            raise SystemExit(f'{entry.db_id}: verification failed {wrong}')
print(changed, 'datasets', 'changed' if write else 'would change (dry run)')
