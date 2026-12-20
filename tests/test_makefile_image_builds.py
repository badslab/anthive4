"""Every image build in the Makefile reads a `git archive` from stdin, never the working tree (GitLab #77).

`make docker-build` ran `docker build ... .`, which sent the working tree
(including a private config/server/ checkout) and tagged it with the
release tag. All `docker build` recipes must now take their context from
`git archive ... | docker build ... -` and be checked by docker/check-image.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _recipes() -> dict[str, list[str]]:
    recipes: dict[str, list[str]] = {}
    current = None
    for line in (REPO / 'Makefile').read_text().splitlines():
        match = re.match(r'^([A-Za-z0-9_.-]+):', line)
        if match and not line.startswith('\t'):
            current = match.group(1)
            recipes[current] = []
        elif line.startswith('\t') and current:
            recipes[current].append(line.strip())
    return recipes


def test_every_docker_build_uses_a_git_archive_on_stdin():
    builds = [(target, line) for target, lines in _recipes().items() for line in lines if 'docker build' in line]
    assert builds
    for target, line in builds:
        assert line.startswith('git archive') and line.rstrip().endswith(' -'), (target, line)


def test_docker_build_is_checked():
    assert any(line.startswith('docker/check-image') for line in _recipes()['docker-build'])


def test_dockerignore_keeps_nested_private_checkouts_out():
    lines = (REPO / '.dockerignore').read_text().splitlines()
    assert 'config/server' in lines


def test_check_image_lets_the_doc_example_sidecar_through():
    """doc/examples/MyStudy2026 ships in the image; its .h5ad.mus is documentation, not data."""
    script = (REPO / 'docker' / 'check-image').read_text()
    forbidden_scan = script.split('# Anywhere in the image')[1].split('# Tracked but excluded')[0]
    assert '-name "*.h5ad.mus"' in forbidden_scan
    assert '-not -path "/opt/anthive4/doc/examples/*"' in forbidden_scan
    assert (REPO / 'doc' / 'examples' / 'MyStudy2026' / 'my_dataset.h5ad.mus').exists()
