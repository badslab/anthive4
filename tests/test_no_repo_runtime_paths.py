"""No tool builds a runtime write path under the repo tree (GitLab #40).

The images mount the tree read-only; every write goes through a lib/config
helper (get_tmp_dir, get_log_dir, get_state_dir, get_webapp_dir). This
guards the pattern `<script dir>.parent.parent / 'tmp'` (and logs, var,
webapp) that ant-tag-propose, ant-curate and ant-build-reports used.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PATTERN = re.compile(r"parent(\.parent)*(\.resolve\(\))? / '(tmp|logs|var|webapp)'")
# Known remaining cases, owned elsewhere; remove the entry when fixed.
ALLOWED = {
    'bin/api/ant-serve',     # _setup_logging falls back to bin/logs when log_dir is unset (GitLab #40, open)
}


def test_no_repo_relative_runtime_dirs():
    files = [p for p in REPO.glob('bin/*/*') if p.is_file()] + [REPO / 'web' / 'ant-browse']
    files += list(REPO.glob('web/*.py')) + list(REPO.glob('lib/*.py'))
    offenders = []
    for path in files:
        rel = str(path.relative_to(REPO))
        if rel in ALLOWED or path.suffix in ('.md',):
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if PATTERN.search(line):
                offenders.append(f'{rel}:{number}: {line.strip()}')
    assert not offenders, '\n'.join(offenders)
