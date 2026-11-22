"""The gene indexes load after the server binds, not in DatabaseRegistry.__init__ (GitLab #112)."""
import ast
from pathlib import Path

SERVE_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-serve'


def _function(tree, class_name, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return next(item for item in node.body if isinstance(item, ast.FunctionDef) and item.name == name)
    raise AssertionError(name)


def test_registry_init_does_not_load_the_gene_indexes_and_the_lifespan_does():
    tree = ast.parse(SERVE_PATH.read_text())
    init = ast.unparse(_function(tree, 'DatabaseRegistry', '__init__'))
    assert '.load()' not in init and 'load_gene_indexes' not in init
    loader = ast.unparse(_function(tree, 'DatabaseRegistry', 'load_gene_indexes'))
    assert 'gene_stats_index.load()' in loader and 'gene_variance_index.load()' in loader
    lifespan = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'lifespan')
    assert 'asyncio.to_thread(registry.load_gene_indexes)' in ast.unparse(lifespan)
