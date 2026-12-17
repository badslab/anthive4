"""One definition per facet statistic and threshold (GitLab #88): the values live in lib/facet_rules.py and BH
in lib/replication.py; the tools and readers refer to them and never define their own."""
from __future__ import annotations

import re
from pathlib import Path

import facet_rules

REPO = Path(__file__).resolve().parent.parent
SHARED = {
    'Q_THRESHOLD': 0.05, 'N_PERMUTATIONS': 10000, 'PERMUTATION_P_FLOOR': 1.0 / 10001, 'P_DISAGREE_FOLD': 10.0,
    'P_DISAGREE_ALPHA': 0.05, 'UNIT_P_CHECK_FRACTION': 0.10, 'AB_EFFECT': 0.2, 'COMPOSITION_ALPHA': 0.05,
    'BRAAK_HIGH_FROM': 3, 'CTRL_SIZE': 50,
}
CONSUMERS = ('lib/facet_results.py', 'lib/facet_module_results.py', 'bin/annot/ant-facet-test',
             'bin/annot/ant-facet-test-modules', 'bin/annot/ant-donor-variability')


def test_the_shared_values_are_unchanged():
    for name, value in SHARED.items():
        assert getattr(facet_rules, name) == value, name


def test_no_consumer_defines_its_own_value_or_bh():
    literal = re.compile(rf"^({'|'.join(SHARED)})\s*(?::[^=]+)?=\s*[-0-9.(]", re.MULTILINE)
    for rel in CONSUMERS:
        source = (REPO / rel).read_text()
        assert not literal.findall(source), (rel, literal.findall(source))
        assert 'def benjamini_hochberg' not in source, rel


def test_the_readers_use_the_shared_objects():
    import facet_module_results
    import facet_results
    import replication
    assert facet_results.Q_THRESHOLD is facet_rules.Q_THRESHOLD
    for name in ('Q_THRESHOLD', 'AB_EFFECT', 'PERMUTATION_P_FLOOR', 'P_DISAGREE_FOLD', 'P_DISAGREE_ALPHA',
                 'UNIT_P_CHECK_FRACTION'):
        assert getattr(facet_module_results, name) is getattr(facet_rules, name), name
    assert callable(replication.benjamini_hochberg)
