"""GitLab #108: the facet tests' R environment has a tracked, pinned spec, an explicit lock and a build target.

The run manifests record R 4.4.3, limma 3.62.1 and edgeR 4.4.0 (``r_versions``); the spec, the lock and
the design doc must name the same versions, and the Makefile must build the env from the lock.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / 'envs' / 'facet-test-r.yml'
LOCK = ROOT / 'envs' / 'facet-test-r.linux-64.explicit.txt'
EXPECTED = {'r-base': '4.4.3', 'bioconductor-limma': '3.62.1', 'bioconductor-edger': '4.4.0'}


def _spec_pins() -> dict:
    spec = yaml.safe_load(SPEC.read_text())
    pins = {}
    for entry in spec['dependencies']:
        name, _, version = str(entry).partition('=')
        pins[name] = version
    return pins


def test_spec_pins_every_package_to_one_version():
    pins = _spec_pins()
    for name, version in EXPECTED.items():
        assert pins.get(name) == version, name
    assert all(version and not version.startswith(('>', '<', '=')) for version in pins.values())
    assert {'r-data.table', 'r-jsonlite'} <= set(pins)        # loaded by facet_test_limma.R


def test_lock_is_explicit_and_holds_the_spec_versions():
    text = LOCK.read_text()
    assert '@EXPLICIT' in text
    urls = [line for line in text.splitlines() if line.startswith('https://')]
    assert urls and all('#' in url for url in urls)          # every package carries its md5
    for name, version in _spec_pins().items():
        assert any(re.search(rf'/{re.escape(name)}-{re.escape(version)}-[^/]+\.(conda|tar\.bz2)#', url)
                   for url in urls), f'{name}={version} not in the lock'


def test_makefile_builds_the_env_from_the_lock_without_touching_an_existing_one():
    makefile = (ROOT / 'Makefile').read_text()
    block = makefile.split('\nfacet-test-r-env:', 1)[1].split('\n\n', 1)[0]
    assert 'envs/facet-test-r.linux-64.explicit.txt' in block
    assert 'micromamba create' in block and 'exists: not touched' in block


def test_design_doc_names_the_versions_and_the_lock():
    doc = (ROOT / 'doc' / 'DESIGN_facet_testing.md').read_text()
    assert 'limma 3.62.1, edgeR 4.4.0, R 4.4.3' in doc
    assert 'envs/facet-test-r.linux-64.explicit.txt' in doc and 'make facet-test-r-env' in doc
