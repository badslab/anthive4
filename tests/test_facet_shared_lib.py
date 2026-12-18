"""GitLab #101: the facet tools share code through lib/, never by loading a sibling script.

``ant-facet-test-modules``, ``ant-score-fleet`` and ``ant-donor-variability`` used to import
``ant-facet-test`` (and ``ant-donor-variability`` also ``ant-facet-test-modules``) with
``SourceFileLoader``, which ran the other script's import-time code under the caller's PEP-723 header.
The shared code lives in ``lib/facet_data.py`` and ``lib/facet_module_data.py``; the scripts import it.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FACET_TOOLS = ('ant-facet-test-modules', 'ant-score-fleet', 'ant-donor-variability')


def _bin_scripts():
    return sorted(path for path in (ROOT / 'bin').glob('*/ant-*') if path.is_file())


def test_no_tool_loads_a_sibling_script():
    offenders = []
    for path in _bin_scripts():
        text = path.read_text(errors='replace')
        if 'SourceFileLoader' in text or 'spec_from_file_location' in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [], f'load lib/ modules instead of sibling scripts: {offenders}'


def test_facet_tools_import_the_shared_lib_modules():
    for name in FACET_TOOLS:
        text = (ROOT / 'bin' / 'annot' / name).read_text()
        assert 'import facet_data' in text, name
        assert 'aft.' not in text and 'aftm.' not in text, name


def test_loading_a_consumer_does_not_execute_the_gene_tool():
    code = (
        'import importlib.machinery, importlib.util, sys\n'
        f'path = {str(ROOT / "bin" / "annot" / "ant-score-fleet")!r}\n'
        'loader = importlib.machinery.SourceFileLoader("fleet_probe", path)\n'
        'spec = importlib.util.spec_from_loader("fleet_probe", loader)\n'
        'module = importlib.util.module_from_spec(spec)\n'
        'loader.exec_module(module)\n'
        'print(sorted(name for name in sys.modules if "facet_test" in name))\n'
        'print("facet_data" in sys.modules)\n')
    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True,
                            cwd=str(ROOT))
    lines = result.stdout.strip().splitlines()
    assert lines[-2] == '[]' and lines[-1] == 'True'


def test_gene_tool_names_are_the_lib_objects():
    import importlib.machinery
    import importlib.util

    import facet_data
    import facet_module_data

    def load(name):
        loader = importlib.machinery.SourceFileLoader(name.replace('-', '_') + '_probe',
                                                      str(ROOT / 'bin' / 'annot' / name))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    gene_tool = load('ant-facet-test')
    for name in ('plan_job', 'build_donor_table', 'dataset_eligibility', 'open_dataset', 'pseudobulk', 'FACETS',
                 'SEED', 'md_file_sha256', 'choose_strata'):
        assert getattr(gene_tool, name) is getattr(facet_data, name), name
    modules_tool = load('ant-facet-test-modules')
    for name in ('control_gene_indices', 'load_module_genes', 'module_in_stratum', 'unit_seed', 'N_BINS'):
        assert getattr(modules_tool, name) is getattr(facet_module_data, name), name
    assert modules_tool.SEED == facet_data.SEED == 20261004
