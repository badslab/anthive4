"""Local Authelia accounts: the one reader and writer of ``users_database.yml``.

Design: ``doc/DESIGN_user_admin.md`` (sections 5 and 6.1). Every writer of the
users file goes through this module: ``bin/ops/ant-adduser``,
``bin/ops/ant-edituser``, ``bin/ops/ant-stack`` (``passwd`` and the seeding of
new users) and the accounts service ``bin/api/ant-accounts`` behind the admin
page. So there is one set of login and e-mail rules, one lock and one audit log.

What it holds:

- the rules: ``LOGIN_RE`` (plus a 32-character cap), ``EMAIL_RE``,
  ``RESERVED_LOGINS`` (the artefact system owners plus the actor labels the
  server writes in its logs), the login derivation from an e-mail
  (``candidate_logins``, ``display_name_from_email``) and the groups an admin
  may assign (``known_groups``);
- pure operations on the parsed ``users:`` mapping (``add_user``,
  ``set_groups``, ``set_disabled``, ``set_profile``, ``set_password_hash``).
  Each raises ``AccountError(status, word, message)`` when a rule says no:
  the last enabled admin stays, nobody removes their own admin group or
  disables themselves, unknown groups are refused, reserved logins and taken
  e-mail addresses too;
- ``UsersFile``: ``read()`` returns records without the password hash;
  ``change(fn, ...)`` takes an exclusive ``flock`` on
  ``users_database.yml.lock``, reads the file and remembers inode, size,
  mtime and sha256, applies ``fn`` to a fresh parse, writes a temporary file
  with fsync, checks the remembered state again just before the rename and,
  when the file changed meanwhile (Authelia writes it itself when a user
  changes a password and does not take our lock), reloads and applies the
  change again, at most three times before answering 409;
- ``generate_password`` (20 alphanumeric characters) and ``hash_password``
  (bcrypt, cost 12, which Authelia verifies whatever its configured
  algorithm), so no tool needs the Authelia binary;
- ``audit``: one JSON line per change in the audit log (time, actor, source,
  action, target and the changed fields; a password reset is the word
  ``password``, never a hash or a plaintext);
- ``RateLimiter``: per-actor limits of the accounts service.

ruamel.yaml writes the file back with its formatting, so a file the page
wrote still diffs cleanly against one written by hand. No FastAPI here.
"""
from __future__ import annotations

import datetime as _dt
import errno
import hashlib
import io
import json
import logging
import os
import re
import secrets
import string
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from artefacts import SYSTEM_OWNERS

log = logging.getLogger('authelia_users')

# ── rules ─────────────────────────────────────────────────────────────────────

#: An address part holds no @, whitespace, control character, comma, angle bracket or double quote:
#: those would turn one address into a list or a display-name form in a mail header.
_EMAIL_PART = r'[^@\s\x00-\x1f\x7f,<>"]+'
EMAIL_RE = re.compile(rf"^{_EMAIL_PART}@{_EMAIL_PART}\.{_EMAIL_PART}$")
LOGIN_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
LOGIN_MAX = 32
TEXT_MAX = 200
#: Group names an admin may type: the same shape as the names in anthive.yaml group lists.
GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
#: Labels ant-serve writes as the actor of a call that has no person behind it
#: (``_require_admin_or_local`` returns local or internal, ``_require_admin`` unknown,
#: the journal and the logs anonymous). No person may log in under one of them.
ACTOR_LABELS = frozenset({'local', 'internal', 'unknown', 'anonymous'})
#: The YAML 1.1 boolean and null words (lower case; the check ignores case). As an unquoted mapping key a
#: YAML 1.1 reader turns them into true, false or null, so the account would not be the login it was given.
YAML_WORDS = frozenset({'y', 'n', 'yes', 'no', 'on', 'off', 'true', 'false', 'null'})
#: Never a login: the artefact system owners (lib/artefacts.py), the actor labels and the YAML words.
RESERVED_LOGINS = frozenset(SYSTEM_OWNERS) | ACTOR_LABELS | YAML_WORDS
#: The groups every site knows, whatever its upload settings say.
BASE_GROUPS = ('admins', 'users')
#: Config keys whose group lists an admin may assign (doc/DESIGN_user_admin.md section 5).
GROUP_SETTING_KEYS = ('library_upload_groups', 'datasets_upload_groups', 'artefacts_upload_groups',
                      'collections_create_groups')
PASSWORD_LENGTH = 20
PASSWORD_ALPHABET = string.ascii_letters + string.digits
BCRYPT_ROUNDS = 12
#: How often ``UsersFile.change`` applies a change again when another writer replaced the file meanwhile.
CHANGE_ATTEMPTS = 3
#: Seconds ``UsersFile.change`` waits for the lock before it answers 503.
LOCK_TIMEOUT_SECONDS = 15.0
AUDIT_SOURCES = ('web', 'cli', 'ant-stack')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")
#: Bidi controls (U+202A to U+202E, U+2066 to U+2069) and zero-width characters (U+200B to U+200F,
#: U+FEFF): they make a name or an address read differently from what it holds.
_INVISIBLE_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


class AccountError(Exception):
    """A rule said no. ``status`` is the HTTP status the service answers with, ``word`` a stable code."""

    def __init__(self, status: int, word: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = int(status)
        self.word = word
        self.message = message
        self.extra = dict(extra)

    def body(self) -> Dict[str, Any]:
        """The JSON body of the error, as the accounts service and ant-serve send it."""
        return {'error': self.word, 'detail': self.message, **self.extra}


def validate_login(login: Any) -> str:
    """The login if it follows the rules, else AccountError 422 (``invalid_login`` or ``reserved_login``)."""
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login) or len(login) > LOGIN_MAX:
        raise AccountError(422, 'invalid_login',
                           f"a login is 1 to {LOGIN_MAX} characters: lowercase letters, digits, _ and -, "
                           f"starting with a letter")
    if login.lower() in RESERVED_LOGINS:
        raise AccountError(422, 'reserved_login', f"{login!r} is reserved for the system; choose another login")
    return login


def validate_email(email: Any) -> str:
    """The e-mail address, trimmed, if it looks like one, else AccountError 422 ``invalid_email``."""
    if not isinstance(email, str):
        raise AccountError(422, 'invalid_email', "the e-mail address must be text")
    email = email.strip()
    if (len(email) > TEXT_MAX or not EMAIL_RE.fullmatch(email) or _CONTROL_RE.search(email)
            or _INVISIBLE_RE.search(email)):
        raise AccountError(422, 'invalid_email', f"not a valid e-mail address (at most {TEXT_MAX} characters)")
    return email


def validate_display_name(name: Any) -> str:
    """The display name, trimmed: 1 to 200 characters, no control, bidi or zero-width characters."""
    if not isinstance(name, str):
        raise AccountError(422, 'invalid_displayname', "the display name must be text")
    name = name.strip()
    if not name or len(name) > TEXT_MAX or _CONTROL_RE.search(name) or _INVISIBLE_RE.search(name):
        raise AccountError(422, 'invalid_displayname',
                           f"the display name must be 1 to {TEXT_MAX} characters without control, "
                           f"direction or zero-width characters")
    return name


def _name_tokens(email: str) -> List[str]:
    local = email.split('@')[0]
    return [token for token in re.split(r"[._\-+]+", local) if token]


def candidate_logins(email: str) -> List[str]:
    """Ordered login candidates for an e-mail address (the ant-adduser rule).

    Several name tokens give the initials (jane.doe -> jd), one token is used
    as it is (carlo). Then <first initial><last token> (jdoe), then the first
    candidate with 2, 3, ... appended. Characters a login may not hold are
    dropped; a candidate that does not start with a letter gets an ``u``
    prefix, and reserved names are skipped.
    """
    tokens = [re.sub(r"[^a-z0-9_-]", '', token.lower()) for token in _name_tokens(email)]
    tokens = [token for token in tokens if token]
    if not tokens:
        raise AccountError(422, 'invalid_email', f"cannot derive a login from {email!r}; give one")

    def fix(candidate: str) -> str:
        candidate = candidate[:LOGIN_MAX]
        return candidate if candidate[:1].isalpha() else ('u' + candidate)[:LOGIN_MAX]

    base = fix(tokens[0] if len(tokens) == 1 else ''.join(token[0] for token in tokens))
    candidates = [base]
    if len(tokens) >= 2:
        candidates.append(fix(tokens[0][0] + tokens[-1]))
    candidates += [fix(f"{base[:LOGIN_MAX - 2]}{number}") for number in range(2, 100)]
    out: List[str] = []
    for candidate in candidates:
        if candidate not in out and candidate not in RESERVED_LOGINS and LOGIN_RE.fullmatch(candidate):
            out.append(candidate)
    return out


def display_name_from_email(email: str) -> str:
    """"Jane Doe" from jane.doe@example.org (the ant-adduser default)."""
    tokens = _name_tokens(email)
    return ' '.join(token.capitalize() for token in tokens) or email.split('@')[0]


def suggest_login(users: Mapping[str, Any], email: str, wanted: Optional[str] = None) -> str:
    """The first free login: ``wanted`` (then wanted2, wanted3, ...) or the e-mail derivation."""
    if wanted:
        options = [wanted] + [f"{wanted[:LOGIN_MAX - 2]}{number}" for number in range(2, 100)]
    else:
        options = candidate_logins(email)
    for option in options:
        if option not in users and option not in RESERVED_LOGINS and LOGIN_RE.fullmatch(option):
            return option
    raise AccountError(409, 'login_taken', "no free login found; give one")


def known_groups(cfg: Optional[Mapping[str, Any]]) -> List[str]:
    """The groups an admin may assign, lower case and sorted: admins, users and every group a setting names.

    The settings are ``library_upload_groups``, ``datasets_upload_groups``,
    ``artefacts_upload_groups``, ``collections_create_groups`` and
    ``journal.triage_groups``. ``cfg`` is the merged config (defaults included).
    """
    cfg = cfg or {}
    names = set(BASE_GROUPS)
    lists: List[Any] = [cfg.get(key) for key in GROUP_SETTING_KEYS]
    journal = cfg.get('journal')
    if isinstance(journal, Mapping):
        lists.append(journal.get('triage_groups'))
    for value in lists:
        if isinstance(value, str):
            value = [value]
        for name in value or []:
            name = str(name).strip().lower()
            if name:
                names.add(name)
    return sorted(names)


# ── records ───────────────────────────────────────────────────────────────────

PUBLIC_FIELDS = ('login', 'displayname', 'email', 'groups', 'disabled')


def _groups_of(entry: Mapping[str, Any]) -> List[str]:
    groups = entry.get('groups') or []
    if isinstance(groups, str):
        groups = [groups]
    return [str(group) for group in groups]


def _is_disabled(entry: Mapping[str, Any]) -> bool:
    return bool(entry.get('disabled'))


def public_record(login: str, entry: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The fields the page and the CLIs show. Never the password hash, never any other key."""
    entry = entry or {}
    return {'login': str(login), 'displayname': str(entry.get('displayname') or ''),
            'email': str(entry.get('email') or ''), 'groups': _groups_of(entry),
            'disabled': _is_disabled(entry)}


def _entry(users: Mapping[str, Any], login: str) -> Dict[str, Any]:
    if not isinstance(login, str) or login not in users:
        raise AccountError(404, 'not_found', f"no account {login!r}")
    entry = users[login]
    if entry is None:
        raise AccountError(409, 'broken_entry', f"the account {login!r} has no fields in the users file")
    return entry


def enabled_admins(users: Mapping[str, Any]) -> List[str]:
    """Logins that are in ``admins`` (any case) and not disabled."""
    return sorted(login for login, entry in users.items()
                  if entry and not _is_disabled(entry)
                  and 'admins' in {group.lower() for group in _groups_of(entry)})


def require_enabled_admin(users: Mapping[str, Any], actor: str) -> None:
    """AccountError 403 ``not_admin`` unless ``actor`` is an enabled member of ``admins`` in ``users``.

    ``users`` is the parsed ``users:`` mapping (or logins mapped to ``public_record``). The accounts service
    calls this on the file it is about to change, under the lock: Authelia sends the groups it cached at
    login, so an admin who was disabled or removed from admins keeps them until its refresh interval.
    The login must match exactly (Authelia's file backend is case sensitive by default).
    """
    entry = users.get(actor) if isinstance(actor, str) else None
    if (not isinstance(entry, Mapping) or _is_disabled(entry)
            or 'admins' not in {group.lower() for group in _groups_of(entry)}):
        raise AccountError(403, 'not_admin', "only an enabled member of admins may manage accounts")


def _login_for_email(users: Mapping[str, Any], email: str) -> Optional[str]:
    wanted = email.strip().lower()
    for login, entry in users.items():
        if entry and str(entry.get('email') or '').strip().lower() == wanted:
            return str(login)
    return None


def _keep_an_admin(users: Mapping[str, Any], before: Sequence[str]) -> None:
    if before and not enabled_admins(users):
        raise AccountError(409, 'last_admin', "this would leave the site without an enabled admin")


# ── operations on the parsed users: mapping ───────────────────────────────────

Change = Dict[str, Any]


def normalise_groups(groups: Iterable[Any], current: Sequence[str] = (),
                     known: Optional[Iterable[str]] = None) -> List[str]:
    """``groups`` deduplicated (case ignored), in order, checked.

    A group the account already has keeps its spelling and may stay even when
    it is not known. A group it does not have yet must be known (when
    ``known`` is given; the CLI tools pass None) and is stored in lower case.
    """
    known_set = None if known is None else {str(name).lower() for name in known}
    current_by_lower = {group.lower(): group for group in current}
    out: List[str] = []
    seen = set()
    unknown: List[str] = []
    for raw in groups:
        if not isinstance(raw, str):
            raise AccountError(422, 'invalid_group', "group names must be text")
        name = raw.strip()
        if not name:
            continue
        lower = name.lower()
        if lower in seen:
            continue
        if lower in current_by_lower:
            out.append(current_by_lower[lower])
            seen.add(lower)
            continue
        if not GROUP_RE.fullmatch(name):
            raise AccountError(422, 'invalid_group', f"{name!r} is not a valid group name")
        if known_set is not None and lower not in known_set:
            unknown.append(name)
            continue
        out.append(lower if known_set is not None else name)
        seen.add(lower)
    if unknown:
        raise AccountError(422, 'unknown_group', f"unknown group(s): {', '.join(unknown)}",
                           valid=sorted(known_set or ()))
    return out


def add_user(users: Any, login: str, email: str, displayname: Optional[str], groups: Optional[Iterable[str]],
             password_hash: str, known: Optional[Iterable[str]] = None) -> Change:
    """Add an account. ``groups`` None or empty gives ``[users]``. Refuses a taken login (409 with the
    next free ``suggestion``) and an e-mail that already has an account (409 with its ``login``)."""
    login = validate_login(login)
    email = validate_email(email)
    displayname = validate_display_name(displayname) if displayname else display_name_from_email(email)
    owner = _login_for_email(users, email)
    if owner is not None:
        raise AccountError(409, 'email_taken', f"{email} already has an account ({owner})", login=owner)
    if login in users:
        raise AccountError(409, 'login_taken', f"the login {login!r} is taken",
                           suggestion=suggest_login(users, email, login))
    group_list = normalise_groups(list(groups or []) or ['users'], (), known)
    if not password_hash or not str(password_hash).startswith('$'):
        raise AccountError(500, 'no_hash', "no password hash given")
    users[login] = {'displayname': displayname, 'password': password_hash, 'email': email,
                    'groups': group_list, 'disabled': False}
    return {'action': 'add', 'target': login,
            'changes': {'displayname': [None, displayname], 'email': [None, email],
                        'groups': [[], group_list], 'disabled': [None, False], 'password': 'set'}}


def set_groups(users: Any, login: str, groups: Iterable[str], actor: Optional[str] = None,
               known: Optional[Iterable[str]] = None) -> Change:
    """Replace an account's groups. ``actor`` is the acting login (None for operator tools)."""
    entry = _entry(users, login)
    before = _groups_of(entry)
    new = normalise_groups(groups, before, known)
    had_admin = 'admins' in {group.lower() for group in before}
    keeps_admin = 'admins' in {group.lower() for group in new}
    if actor and actor == login and had_admin and not keeps_admin:
        raise AccountError(409, 'self_lockout', "you cannot remove admins from your own account")
    admins_before = enabled_admins(users)
    if new == before:
        return {'action': 'groups', 'target': login, 'changes': {}}
    entry['groups'] = new
    try:
        _keep_an_admin(users, admins_before)
    except AccountError:
        entry['groups'] = before
        raise
    return {'action': 'groups', 'target': login, 'changes': {'groups': [before, new]}}


def set_disabled(users: Any, login: str, disabled: bool, actor: Optional[str] = None) -> Change:
    """Disable or enable an account. Nobody disables themselves or the last enabled admin."""
    if not isinstance(disabled, bool):
        raise AccountError(422, 'invalid_disabled', "disabled must be true or false")
    entry = _entry(users, login)
    before = _is_disabled(entry)
    if disabled and actor and actor == login:
        raise AccountError(409, 'self_lockout', "you cannot disable your own account")
    if before == disabled:
        return {'action': 'disable' if disabled else 'enable', 'target': login, 'changes': {}}
    admins_before = enabled_admins(users)
    entry['disabled'] = disabled
    try:
        _keep_an_admin(users, admins_before)
    except AccountError:
        entry['disabled'] = before
        raise
    return {'action': 'disable' if disabled else 'enable', 'target': login,
            'changes': {'disabled': [before, disabled]}}


def set_profile(users: Any, login: str, displayname: Optional[str] = None,
                email: Optional[str] = None) -> Change:
    """Change the display name and/or the e-mail address. An e-mail another account has is refused."""
    entry = _entry(users, login)
    changes: Dict[str, Any] = {}
    if displayname is not None:
        name = validate_display_name(displayname)
        old = str(entry.get('displayname') or '')
        if name != old:
            entry['displayname'] = name
            changes['displayname'] = [old, name]
    if email is not None:
        address = validate_email(email)
        owner = _login_for_email(users, address)
        if owner is not None and owner != login:
            raise AccountError(409, 'email_taken', f"{address} already has an account ({owner})", login=owner)
        old = str(entry.get('email') or '')
        if address != old:
            entry['email'] = address
            changes['email'] = [old, address]
    return {'action': 'profile', 'target': login, 'changes': changes}


def set_password_hash(users: Any, login: str, password_hash: str) -> Change:
    """Replace an account's password hash. The audit says ``password``, never the hash."""
    entry = _entry(users, login)
    if not password_hash or not str(password_hash).startswith('$'):
        raise AccountError(500, 'no_hash', "no password hash given")
    entry['password'] = password_hash
    return {'action': 'password', 'target': login, 'changes': {'password': 'reset'}}


# ── passwords ─────────────────────────────────────────────────────────────────

def generate_password(length: int = PASSWORD_LENGTH) -> str:
    """A random password of ``length`` letters and digits (20 give about 119 bits)."""
    return ''.join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def hash_password(plaintext: str, rounds: int = BCRYPT_ROUNDS) -> str:
    """bcrypt digest of ``plaintext``. Authelia verifies $2b$ digests whatever its configured algorithm."""
    import bcrypt  # noqa: PLC0415 - only the writers need it
    if not plaintext:
        raise AccountError(422, 'empty_password', "the password is empty")
    data = plaintext.encode('utf-8')
    if len(data) > 72:
        raise AccountError(422, 'password_too_long', "bcrypt uses at most 72 bytes of a password")
    return bcrypt.hashpw(data, bcrypt.gensalt(rounds=rounds)).decode()


# ── audit log and rate limit ──────────────────────────────────────────────────

def audit(path: Optional[Path], entry: Mapping[str, Any]) -> None:
    """Append one JSON line to the audit log (created 0600 in a 0700 folder). ``None`` writes nothing.

    The caller passes no secret: a password change is recorded as the word ``password``.
    """
    if path is None:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    line = json.dumps({'time': _dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds'), **entry},
                      sort_keys=True, ensure_ascii=False, default=str)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (line + '\n').encode('utf-8'))
    finally:
        os.close(fd)


def default_audit_log(users_path: Path, state_dir: Optional[Path] = None) -> Optional[Path]:
    """Where a tool writes its audit lines: ``<state_dir>/accounts/audit.log``.

    A users file in the stack layout (``<state_dir>/authelia/users/users_database.yml``)
    names its own state_dir; otherwise ``state_dir`` is used, and None without one.
    """
    users_path = Path(users_path)
    if users_path.parent.name == 'users' and users_path.parent.parent.name == 'authelia':
        return users_path.parent.parent.parent / 'accounts' / 'audit.log'
    if state_dir is not None:
        return Path(state_dir) / 'accounts' / 'audit.log'
    return None


def operator_name() -> str:
    """The Unix user running a CLI tool, for the audit line."""
    import getpass  # noqa: PLC0415
    try:
        return getpass.getuser() or 'operator'
    except Exception:  # noqa: BLE001 - no passwd entry in a container
        return 'operator'


def cli_paths(explicit: Optional[str], legacy: Optional[Path] = None,
              audit_log: Optional[str] = None) -> Tuple[Path, Optional[Path], Optional[str]]:
    """(users file, audit log, note) for ant-adduser and ant-edituser.

    ``-f`` wins; else ``authelia_users_file`` from the config (env
    ANTHIVE_AUTHELIA_USERS_FILE); else the dev box's ``legacy`` file inside the
    repo, with a note asking to set the key. The audit log is ``audit_log``,
    else ``<state_dir>/accounts/audit.log`` (the users file's own state_dir in
    the stack layout, the config's state_dir for the configured or legacy
    file), else none.
    """
    state_dir: Optional[Path] = None
    configured: Optional[Path] = None
    try:
        import config  # noqa: PLC0415
        cfg = config.load_config()
        configured = config.get_authelia_users_file(cfg)
        state_dir = config.get_state_dir(cfg, create=False)
    except Exception:  # noqa: BLE001 - a host without a usable anthive.yaml: -f is needed then
        cfg = None
    note = None
    if explicit:
        path = Path(explicit)
        state_dir = None
    elif configured is not None:
        path = configured
    elif legacy is not None and Path(legacy).is_file():
        path = Path(legacy)
        note = (f"note: using {path}; set authelia_users_file in anthive.yaml "
                f"(or ANTHIVE_AUTHELIA_USERS_FILE) to name the users file")
    else:
        raise AccountError(2, 'no_users_file', "no users file: pass -f PATH or set authelia_users_file in "
                                              "anthive.yaml (env ANTHIVE_AUTHELIA_USERS_FILE)")
    log = Path(audit_log) if audit_log else default_audit_log(path, state_dir)
    return path, log, note


class RateLimiter:
    """At most ``limit`` events per key in any ``window`` seconds (0: no limit). In memory, per process."""

    def __init__(self, limit: int, window: float, what: str, clock: Callable[[], float] = time.monotonic):
        self.limit = int(limit)
        self.window = float(window)
        self.what = what
        self._clock = clock
        self._hits: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        """Count one event for ``key``, or raise AccountError 429 when the limit is reached."""
        if self.limit <= 0:
            return
        now = self._clock()
        with self._lock:
            recent = [stamp for stamp in self._hits.get(key, []) if now - stamp < self.window]
            if len(recent) >= self.limit:
                self._hits[key] = recent
                raise AccountError(429, 'rate_limited',
                                   f"at most {self.limit} {self.what} per {int(self.window)} s; try again later")
            recent.append(now)
            self._hits[key] = recent


# ── the file ──────────────────────────────────────────────────────────────────

def _yaml():
    from ruamel.yaml import YAML  # noqa: PLC0415
    handler = YAML()
    handler.preserve_quotes = True
    return handler


FileState = Optional[Tuple[int, int, int, str]]


def _file_state(path: Path) -> Tuple[FileState, Optional[bytes]]:
    try:
        data = path.read_bytes()
        info = os.stat(path)
    except FileNotFoundError:
        return None, None
    return (info.st_ino, info.st_size, info.st_mtime_ns, hashlib.sha256(data).hexdigest()), data


class UsersFile:
    """One Authelia ``users_database.yml``: read without hashes, change under the lock with a re-check.

    ``audit_log`` (optional) receives one line per change that changed something.
    """

    #: Test hook: called with the path just before the re-check and rename (simulates Authelia writing).
    _before_replace: Optional[Callable[[Path], None]] = None

    def __init__(self, path: Path, audit_log: Optional[Path] = None,
                 lock_timeout: float = LOCK_TIMEOUT_SECONDS) -> None:
        # A symlink is followed once, here: the file is replaced by rename, and renaming onto the link would
        # turn it into a second, separate file (ant-stack leaves the old path as a link after the move).
        self.path = Path(os.path.realpath(path)) if Path(path).is_symlink() else Path(path)
        self.audit_log = Path(audit_log) if audit_log else None
        self.lock_path = self.path.with_name(self.path.name + '.lock')
        self.lock_timeout = float(lock_timeout)

    # reading

    def _parse(self, data: Optional[bytes], create: bool):
        handler = _yaml()
        if data is None:
            if not create:
                raise AccountError(503, 'no_users_file', f"the users file {self.path} does not exist")
            from ruamel.yaml.comments import CommentedMap  # noqa: PLC0415
            doc = CommentedMap()
            doc['users'] = CommentedMap()
            return handler, doc
        try:
            doc = handler.load(io.BytesIO(data)) if data.strip() else None
        except Exception as error:  # noqa: BLE001 - any parser error (syntax, duplicate key, encoding) is a bad file
            raise AccountError(503, 'bad_users_file',
                               f"{self.path} is not valid YAML ({type(error).__name__}); fix it by hand") from None
        if doc is None and create:
            from ruamel.yaml.comments import CommentedMap  # noqa: PLC0415
            doc = CommentedMap()
        if not isinstance(doc, dict):
            raise AccountError(503, 'bad_users_file', f"{self.path} is not a YAML mapping")
        if doc.get('users') is None:
            if not create and 'users' not in doc:
                raise AccountError(503, 'bad_users_file', f"{self.path} has no top-level 'users:' mapping")
            from ruamel.yaml.comments import CommentedMap  # noqa: PLC0415
            doc['users'] = CommentedMap()
        if not isinstance(doc['users'], dict):
            raise AccountError(503, 'bad_users_file', f"'users:' in {self.path} is not a mapping")
        broken = [str(login) for login, entry in doc['users'].items()
                  if entry is not None and not isinstance(entry, dict)]
        if broken:
            raise AccountError(503, 'bad_users_file',
                               f"the entry of {', '.join(sorted(broken))} in {self.path} is not a mapping; "
                               f"fix it by hand")
        return handler, doc

    def exists(self) -> bool:
        return self.path.is_file()

    def read(self) -> List[Dict[str, Any]]:
        """Every account as ``public_record`` (no password hash), sorted by login."""
        _state, data = _file_state(self.path)
        _handler, doc = self._parse(data, create=False)
        return [public_record(login, entry) for login, entry in sorted(doc['users'].items())]

    def get(self, login: str) -> Dict[str, Any]:
        """One account as ``public_record``; AccountError 404 when there is none."""
        for record in self.read():
            if record['login'] == login:
                return record
        raise AccountError(404, 'not_found', f"no account {login!r}")

    # writing

    def _acquire(self):
        import fcntl  # noqa: PLC0415
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as error:
                if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    os.close(fd)
                    raise
            if time.monotonic() >= deadline:
                os.close(fd)
                raise AccountError(503, 'busy', "another tool is changing the users file; try again")
            time.sleep(0.05)

    def _write_temp(self, handler, doc) -> Path:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                handler.dump(doc, out)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return tmp

    def change(self, apply: Callable[[Any], Change], actor: str, source: str, create: bool = False,
               attempts: int = CHANGE_ATTEMPTS) -> Change:
        """Apply ``apply(users_mapping)`` under the lock and write the file; return its change record.

        ``apply`` runs on a fresh parse each attempt, so it must not have side effects outside the
        mapping (generate a password before calling). A change record with no ``changes`` writes
        nothing. ``create`` allows a missing file (the first seed). ``actor`` and ``source`` go to the
        audit line.
        """
        from durable_io import fsync_dir  # noqa: PLC0415
        if source not in AUDIT_SOURCES:
            raise ValueError(f"unknown audit source {source!r}")
        fd = self._acquire()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            for _attempt in range(max(1, attempts)):
                state, data = _file_state(self.path)
                handler, doc = self._parse(data, create)
                record = apply(doc['users'])
                if not record.get('changes'):
                    return record
                tmp = self._write_temp(handler, doc)
                try:
                    hook = type(self)._before_replace
                    if hook is not None:
                        hook(self.path)
                    if _file_state(self.path)[0] != state:
                        continue        # another writer (Authelia) replaced the file: apply again
                    os.replace(tmp, self.path)
                finally:
                    tmp.unlink(missing_ok=True)
                fsync_dir(self.path.parent)
                try:
                    audit(self.audit_log, {'actor': actor, 'source': source, **record})
                except Exception as error:  # noqa: BLE001 - the change is on disk: report it, do not lose it
                    # A 500 here would lose a generated password whose hash is already in the file.
                    log.error("audit line not written for %s on %s by %s (%s: %s)", record.get('action'),
                              record.get('target'), actor, type(error).__name__, error)
                return record
            raise AccountError(409, 'concurrent_change',
                               "the users file kept changing while this change was written; try again")
        finally:
            os.close(fd)    # closing the descriptor drops the flock

    def verify(self, login: str, expected: Mapping[str, Any]) -> bool:
        """True when ``login``'s public record still carries every ``expected`` field (read now)."""
        try:
            record = self.get(login)
        except AccountError:
            return False
        return all(record.get(key) == value for key, value in expected.items())

    def has_hash(self, login: str, password_hash: str) -> bool:
        """True when ``login``'s stored hash is ``password_hash`` (read now; nothing is returned)."""
        try:
            _handler, doc = self._parse(_file_state(self.path)[1], create=False)
        except AccountError:
            return False
        entry = doc['users'].get(login) or {}
        return str(entry.get('password') or '') == password_hash
