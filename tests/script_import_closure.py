"""Run a bin/ tool in a fresh interpreter that may import only what the tool's PEP-723 header names.

A ``bin/<domain>/ant-*`` tool runs on a host through its own uv environment, built from its header. The test
interpreter has every package of the image lock, so a lib module that a tool reaches lazily and that needs a
package the header leaves out passes every in-process test and crashes on the host (2.54.1: ``ant share copy``
reached ``dataset_deposit`` -> ``ingest_pipeline`` -> ``ingest_md_fill`` -> ``import numpy``).

:func:`run_scenario` starts ``python -m script_import_closure <scenario> <world>`` with ``PYTHONPATH=lib:tests``.
The child imports the header's packages (their own imports are allowed with them), then installs a meta path
finder that refuses every other top-level module that is not the standard library, a ``lib/`` module or a test
helper, loads the tool from its file and runs one scenario on a prepared world. A refused import that comes from
repository code is recorded, whether or not the caller caught the ImportError (a silent degrade counts too).
The child prints one JSON line (``CLOSURE_RESULT {...}``) with the exit codes and the refused imports.

:class:`DiskS3` is the S3 the scenarios read: physical buckets as folders below a root, the object metadata in a
sidecar JSON, so the parent (which prepares the world) and the child see the same objects. Read calls only; any
write call fails. No numpy here: the child imports this module before the finder is in place.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent
HEADER_RE = re.compile(r'^# /// script\s*$(.*?)^# ///\s*$', re.M | re.S)
DEPS_RE = re.compile(r'dependencies\s*=\s*\[(.*?)\]', re.S)
ITEM_RE = re.compile(r'"([^"]+)"|\'([^\']+)\'')
NAME_RE = re.compile(r'^\s*([A-Za-z0-9_.\-]+)')
#: distribution name -> the top-level module it provides, where the two differ
IMPORT_NAMES = {'pyyaml': 'yaml', 'ruamel.yaml': 'ruamel', 'scikit-learn': 'sklearn', 'pillow': 'PIL'}
RESULT_PREFIX = 'CLOSURE_RESULT '


def header_imports(script: Path) -> List[str]:
    """The top-level module names of the packages a script's PEP-723 header lists."""
    text = Path(script).read_text()
    header = HEADER_RE.search(text)
    deps = DEPS_RE.search(header.group(1)) if header else None
    names = []
    for first, second in ITEM_RE.findall(deps.group(1) if deps else ''):
        match = NAME_RE.match(first or second)
        if match:
            dist = match.group(1).lower()
            names.append(IMPORT_NAMES.get(dist, dist.replace('-', '_')))
    return names


def _local_modules() -> set:
    names = set()
    for folder in (REPO / 'lib', REPO / 'tests'):
        for entry in folder.iterdir():
            if entry.suffix == '.py':
                names.add(entry.stem)
            elif entry.is_dir() and (entry / '__init__.py').exists():
                names.add(entry.name)
    return names


class _HeaderOnly(importlib.abc.MetaPathFinder):
    """Refuses every top-level module outside ``allowed``; records the refusals that repository code asked for."""

    def __init__(self, allowed: set):
        self.allowed = allowed
        self.refused: List[Dict[str, str]] = []

    def find_spec(self, fullname, path=None, target=None):  # noqa: D102
        top = fullname.split('.', 1)[0]
        if top in self.allowed:
            return None
        caller = self._repo_caller()
        if caller and not any(item['module'] == top for item in self.refused):
            self.refused.append({'module': top, 'from': caller})
        raise ModuleNotFoundError(f'No module named {top!r} (not in the script header)', name=top)

    @staticmethod
    def _repo_caller() -> str:
        frame = sys._getframe(2)
        while frame is not None:
            filename = frame.f_code.co_filename
            if not filename.startswith('<frozen') and filename != __file__:
                try:
                    rel = Path(filename).resolve().relative_to(REPO)
                except ValueError:
                    return ''
                return f'{rel}:{frame.f_lineno}' if rel.parts[0] in ('lib', 'bin', 'web') else ''
            frame = frame.f_back
        return ''


def install_header_only(script: Path) -> _HeaderOnly:
    """Import the header's packages, then refuse everything else that is not stdlib or repository code."""
    for name in header_imports(script):
        __import__(name)
    allowed = ({name.split('.', 1)[0] for name in sys.modules} | set(sys.stdlib_module_names) | _local_modules()
               | {'__main__'})
    finder = _HeaderOnly(allowed)
    sys.meta_path.insert(0, finder)
    return finder


def load_tool(script: Path, name: str) -> Any:
    loader = importlib.machinery.SourceFileLoader(name, str(script))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


# ── an S3 on disk ────────────────────────────────────────────────────────────────


class DiskS3Error(Exception):
    """botocore ClientError look-alike (``response['Error']['Code']``)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {'Error': {'Code': code}}


class _Body:
    def __init__(self, data: bytes):
        self._stream = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)

    def iter_chunks(self, chunk_size: int = 1024 * 1024):
        while True:
            chunk = self._stream.read(chunk_size)
            if not chunk:
                return
            yield chunk


class DiskS3:
    """Physical buckets as folders below ``root``; ``<key>.__meta__.json`` holds an object's metadata."""

    META = '.__meta__.json'

    def __init__(self, root: Path):
        self.root = Path(root)

    def put(self, bucket: str, key: str, body: bytes, metadata: Optional[Dict[str, str]] = None) -> str:
        path = self.root / bucket / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        Path(str(path) + self.META).write_text(json.dumps(metadata or {}))
        return hashlib.md5(body).hexdigest()  # noqa: S324 - a single-part S3 ETag

    def _entry(self, bucket: str, key: str) -> Dict[str, Any]:
        path = self.root / bucket / key
        if key.endswith(self.META) or not path.is_file():
            raise DiskS3Error('404')
        body = path.read_bytes()
        return {'body': body, 'etag': hashlib.md5(body).hexdigest(),  # noqa: S324
                'metadata': json.loads(Path(str(path) + self.META).read_text()),
                'mtime': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)}

    def get_paginator(self, name: str):
        assert name == 'list_objects_v2'
        fake = self

        class Paginator:
            def paginate(self, Bucket: str, Prefix: str = '', **kwargs):  # noqa: N803
                folder = fake.root / Bucket
                contents = []
                for path in sorted(folder.rglob('*')) if folder.is_dir() else []:
                    key = path.relative_to(folder).as_posix()
                    if path.is_file() and not key.endswith(fake.META) and key.startswith(Prefix):
                        entry = fake._entry(Bucket, key)
                        contents.append({'Key': key, 'Size': len(entry['body']), 'ETag': f'"{entry["etag"]}"',
                                         'LastModified': entry['mtime']})
                return [{'Contents': contents}]
        return Paginator()

    def head_object(self, Bucket: str, Key: str, **kwargs):  # noqa: N803
        entry = self._entry(Bucket, Key)
        return {'ETag': f'"{entry["etag"]}"', 'ContentLength': len(entry['body']), 'Metadata': entry['metadata'],
                'LastModified': entry['mtime']}

    def get_object(self, Bucket: str, Key: str, IfMatch: Optional[str] = None, **kwargs):  # noqa: N803
        entry = self._entry(Bucket, Key)
        if IfMatch is not None and IfMatch != f'"{entry["etag"]}"':
            raise DiskS3Error('PreconditionFailed')
        return {'Body': _Body(entry['body']), 'ETag': f'"{entry["etag"]}"', 'ContentLength': len(entry['body']),
                'Metadata': entry['metadata']}

    def download_file(self, Bucket: str, Key: str, Filename: str, Config: Any = None,  # noqa: N803
                      Callback: Any = None) -> None:
        """As boto3: a temporary file next to the target, renamed over it."""
        body = self._entry(Bucket, Key)['body']
        target = Path(Filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + '.partial-download')
        partial.write_bytes(body)
        os.replace(partial, target)
        if Callback is not None:
            Callback(len(body))

    def __getattr__(self, name: str):
        raise AssertionError(f'DiskS3 is read only: {name} called')


# ── scenarios (run in the child) ────────────────────────────────────────────────


def _main_exit(call) -> int:
    try:
        result = call()
    except SystemExit as stop:
        return int(stop.code or 0) if not isinstance(stop.code, str) else 1
    return int(result or 0)


def scenario_ant_share(world: Path, finder: _HeaderOnly) -> Dict[str, Any]:
    """``ant share copy --dry-run``, ``copy --no-commit``, ``status``, ``status --write-status``."""
    tool = load_tool(REPO / 'bin/ops/ant-share', 'ant_share_closure')
    client = DiskS3(world / 's3')
    tool._client = lambda site_storage, probing=False: client
    owner = str(world / 'owner')
    return {'copy_dry_run': tool.main(['copy', 'PG/DS', '--from', owner, '--dry-run']),
            'copy': tool.main(['copy', 'PG/DS', '--from', owner, '--no-commit']),
            'status': tool.main(['status']),
            'write_status': tool.main(['status', '--write-status', str(world / 'share_status.json')])}


def scenario_ant_sync(world: Path, finder: _HeaderOnly) -> Dict[str, Any]:
    """``ant sync pull --include-copies --include-duckdb --no-library --no-artefacts``, then the same again."""
    tool = load_tool(REPO / 'bin/ops/ant-sync', 'ant_sync_closure')
    client = DiskS3(world / 's3')
    tool._s3_client = lambda s3_cfg: client
    argv = ['ant-sync', 'pull', '--include-copies', '--include-duckdb', '--no-library', '--no-artefacts']
    results = {}
    for name in ('pull', 'pull_again'):
        sys.argv = argv
        results[name] = _main_exit(tool.main)
    return results


def scenario_ant_storage(world: Path, finder: _HeaderOnly) -> Dict[str, Any]:
    """``ant storage status`` and ``check``."""
    tool = load_tool(REPO / 'bin/ops/ant-storage', 'ant_storage_closure')
    client = DiskS3(world / 's3')
    tool._client = lambda site_storage, probing=False: client
    return {'status': tool.main(['status']), 'check': tool.main(['check'])}


def scenario_ant_stack(world: Path, finder: _HeaderOnly) -> Dict[str, Any]:
    """``copied_dataset_check`` of a keyless site (reads the host's share status file)."""
    tool = load_tool(REPO / 'bin/ops/ant-stack', 'ant_stack_closure')
    site = {'_h5adstore': world / 'reader', '_state': world / 'state', '_storage': None,
            's3': {'enabled': False, 'api_access': 'none'}}
    problems = tool.copied_dataset_check(site)
    return {'ids': sorted({getattr(problem, 'id', '') for problem in problems})}


SCENARIOS = {'ant-share': ('bin/ops/ant-share', scenario_ant_share),
             'ant-sync': ('bin/ops/ant-sync', scenario_ant_sync),
             'ant-storage': ('bin/ops/ant-storage', scenario_ant_storage),
             'ant-stack': ('bin/ops/ant-stack', scenario_ant_stack)}


def run_scenario(name: str, world: Path, config_path: Path, timeout: float = 300) -> Dict[str, Any]:
    """Run one scenario in a child interpreter (the test interpreter, with only the header's packages allowed)."""
    env = {**os.environ, 'ANTHIVE_CONFIG': str(config_path), 'PYTHONPATH': f'{REPO / "lib"}:{REPO / "tests"}',
           'PYTHONUNBUFFERED': '1'}
    for key in ('ANTHIVE_H5ADSTORE', 'ANTHIVE_STATE_DIR', 'ANTHIVE_SHARE_STATUS_FILE', 'ANTHIVE_API_URL'):
        env.pop(key, None)
    proc = subprocess.run([sys.executable, '-m', 'script_import_closure', name, str(world)], env=env,
                          cwd=str(world), capture_output=True, text=True, timeout=timeout)
    for line in proc.stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            result = json.loads(line[len(RESULT_PREFIX):])
            result['stdout'], result['stderr'] = proc.stdout, proc.stderr
            return result
    raise AssertionError(f'{name}: no result (exit {proc.returncode})\n--- stdout\n{proc.stdout[-4000:]}\n'
                         f'--- stderr\n{proc.stderr[-4000:]}')


def _child(name: str, world: Path) -> None:
    script, scenario = SCENARIOS[name]
    finder = install_header_only(REPO / script)
    error = ''
    results: Dict[str, Any] = {}
    try:
        with contextlib.redirect_stdout(sys.stderr):
            results = scenario(world, finder)
    except BaseException as exc:  # noqa: BLE001 - the parent reports it
        import traceback
        traceback.print_exc()
        error = f'{type(exc).__name__}: {exc}'
    print(RESULT_PREFIX + json.dumps({'results': results, 'refused': finder.refused, 'error': error}), flush=True)


if __name__ == '__main__':
    _child(sys.argv[1], Path(sys.argv[2]))
