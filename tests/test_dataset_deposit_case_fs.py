"""Group existence uses exact names, also on a case-insensitive filesystem (GitLab #44).

On APFS, or a store bind-mounted from a Mac, ``(store / 'old2020').is_dir()``
is true when the folder is ``Old2020``, so a deposit to ``old2020`` counted
as the existing group and the case-clash rule was skipped. The test makes
``Path.is_dir`` / ``Path.exists`` / ``Path.is_file`` case-insensitive under
the store and checks that ``old2020`` is still refused and reported as a
clash, while ``Old2020`` keeps working.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import dataset_deposit as dd
from tests.deposit_helpers import ADMIN, ALICE, make_service, simple_deposit


def _case_insensitive_under(monkeypatch, root: Path) -> None:
    root = root.resolve()
    real = {name: getattr(Path, name) for name in ('is_dir', 'exists', 'is_file')}

    def resolve_case(path: Path) -> Path:
        try:
            rel = Path(path).resolve().relative_to(root)
        except ValueError:
            return path
        current = root
        for part in rel.parts:
            match = None
            if real['is_dir'](current):
                match = next((entry for entry in current.iterdir() if entry.name.lower() == part.lower()), None)
            current = match if match is not None else current / part
        return current

    for name, original in real.items():
        monkeypatch.setattr(Path, name, lambda self, _original=original, **kw: _original(resolve_case(self), **kw))


def test_lower_case_name_is_not_the_existing_group(tmp_path, monkeypatch):
    service = make_service(tmp_path, [time.time()])
    store = tmp_path / 'store'
    assert (store / 'Old2020' / 'index.md').exists()
    _case_insensitive_under(monkeypatch, store)
    assert (store / 'old2020').is_dir()                      # the fake filesystem folds case, like APFS

    with pytest.raises(dd.DepositError) as exc:
        service.create(ALICE, simple_deposit(group='old2020')[0])
    assert exc.value.body['status'] == 'invalid_data_project'
    assert 'other letter case' in exc.value.body['message']
    with pytest.raises(dd.DepositError) as exc:
        service.create(ADMIN, simple_deposit(group='old2020')[0])
    assert 'Old2020' in exc.value.body['message']

    info = service.group_info(ALICE, 'old2020')
    assert info['exists'] is False and info['may_create'] is False
    assert service.group_info(ALICE, 'Old2020')['exists'] is True
