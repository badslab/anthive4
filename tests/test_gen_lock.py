"""docker/gen-lock writes nothing when the compile fails, and --check sees a lock from another input (GitLab #76).

Before, the `.in` was written before the compile, so a failed compile left a
new `.in` next to the old lock and `--check` passed. Now the lock records the
sha256 of its input and `--check` compares both.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def gen_lock(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader('gen_lock_under_test', str(REPO / 'docker' / 'gen-lock'))
    spec = importlib.util.spec_from_loader('gen_lock_under_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    docker = tmp_path / 'docker'
    docker.mkdir()
    for name in ('lock-overrides.txt', 'requirements-app.in', 'requirements-app.lock'):
        shutil.copyfile(REPO / 'docker' / name, docker / name)
    monkeypatch.setattr(module, 'DOCKER', docker)
    return module


def _main(module, monkeypatch, *argv) -> int:
    monkeypatch.setattr(sys, 'argv', ['gen-lock', *argv])
    return module.main()


def test_committed_lock_matches_its_input(gen_lock, monkeypatch):
    assert _main(gen_lock, monkeypatch, '--check') == 0


def test_check_fails_when_the_lock_was_compiled_from_another_input(gen_lock, monkeypatch):
    lock = gen_lock.DOCKER / 'requirements-app.lock'
    lock.write_text(lock.read_text().replace(gen_lock.INPUT_HASH_PREFIX, gen_lock.INPUT_HASH_PREFIX + '0'))
    assert _main(gen_lock, monkeypatch, '--check') == 1


def test_a_failed_compile_changes_nothing(gen_lock, monkeypatch):
    overrides = gen_lock.DOCKER / 'lock-overrides.txt'
    overrides.write_text(overrides.read_text() + '\nsome-new-package>=1\n')   # the input changes
    before = {name: (gen_lock.DOCKER / name).read_bytes() for name in ('requirements-app.in',
                                                                       'requirements-app.lock')}

    def failing_run(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(gen_lock.subprocess, 'run', failing_run)
    assert _main(gen_lock, monkeypatch) == 1
    after = {name: (gen_lock.DOCKER / name).read_bytes() for name in before}
    assert after == before
    assert _main(gen_lock, monkeypatch, '--check') == 1      # still reported stale, not silently passing


def test_lock_input_hash_reads_the_header(gen_lock):
    text = '# GENERATED ...\n# input sha256: abc\nfoo==1\n'
    assert gen_lock.lock_input_hash(text) == 'abc'
    assert gen_lock.lock_input_hash('# GENERATED\nfoo==1\n') is None
