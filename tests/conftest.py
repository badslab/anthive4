"""Shared fixtures for anthive tests."""

import os
import sys
from pathlib import Path

import pytest

# Tests never read the checkout's site config: anthive.yaml in a developer's checkout names that site's buckets
# and keys, and the S3 gate then refuses the test buckets (2.54.0 release run). A run in the main checkout must
# behave like one in a fresh clone or in CI, so ANTHIVE_CONFIG points at a file that does not exist (defaults
# only). A test that needs a config writes its own and sets ANTHIVE_CONFIG itself.
if os.environ.get('ANTHIVE_TESTS_USE_SITE_CONFIG') != '1':
    os.environ['ANTHIVE_CONFIG'] = '/nonexistent/anthive-tests/anthive.yaml'

# Ensure lib/ is importable (mirrors runtime PYTHONPATH=lib)
_lib_dir = str(Path(__file__).parent.parent / "lib")
if _lib_dir not in sys.path:
    sys.path.insert(0, _lib_dir)


@pytest.fixture
def sample_md_content():
    """Valid YAML-frontmatter markdown string."""
    return (
        "---\n"
        "title: Test Dataset\n"
        "version: '1.0'\n"
        "annotation:\n"
        "  organism: human\n"
        "  sex: female\n"
        "---\n"
        "\n"
        "Some body text.\n"
    )


@pytest.fixture
def anthive_root():
    """Return the real anthive repo root (for reading anthive.default.yaml)."""
    return Path(__file__).parent.parent
