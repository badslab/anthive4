"""bin/meta/ant-check is only a wrapper (GitLab #58).

It used to carry ~800 lines of dead code, among them a check_duckdb_file that
moved the .duckdb to .deleted on any exception (also the IOException DuckDB
raises while ant-serve holds the file). The script is parsed here, never run.
"""
import ast
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / 'bin' / 'meta' / 'ant-check'


def test_ant_check_is_a_stdlib_only_wrapper():
    source = SCRIPT.read_text()
    tree = ast.parse(source)
    functions = [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]
    assert functions == ['main']
    imported = {alias.name.split('.')[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split('.')[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module}
    assert imported <= {'argparse', 'subprocess', 'sys', 'pathlib'}
    assert '.deleted' not in source and 'unlink' not in source and 'rename' not in source
    assert '# dependencies = []' in source
