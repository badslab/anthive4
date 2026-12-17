"""lib/authelia_users.py: the one reader and writer of Authelia's users file (doc/DESIGN_user_admin.md).

Synthetic users files only; the hashes are fake strings except where bcrypt itself is tested.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import textwrap
import time
from pathlib import Path

import pytest

import artefacts
import authelia_users as au
from authelia_users import AccountError

FAKE_HASH = '$2b$12$' + 'x' * 53

USERS_YAML = textwrap.dedent("""\
    # site users, edited by hand once
    users:
      boss:
        displayname: "Big Boss"
        password: "$2b$12$bosshashbosshashbosshashbosshashbosshashbosshashbossh"
        email: boss@example.org
        groups:
          - admins
          - users
        disabled: false
      jd:
        displayname: Jane Doe   # keeps this comment
        password: "$2b$12$janehashjanehashjanehashjanehashjanehashjanehashjaneh"
        email: jane.doe@example.org
        groups: [users, Legacy-Group]
    """)


@pytest.fixture
def users_file(tmp_path):
    path = tmp_path / 'authelia' / 'users' / 'users_database.yml'
    path.parent.mkdir(parents=True)
    path.write_text(USERS_YAML)
    return au.UsersFile(path, audit_log=tmp_path / 'accounts' / 'audit.log')


def _audit_lines(users_file):
    if not users_file.audit_log.exists():
        return []
    return [json.loads(line) for line in users_file.audit_log.read_text().splitlines()]


# ── rules ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('email, first, second', [
    ('jane.doe@example.org', 'jd', 'jdoe'),
    ('bert.bobjes@example.org', 'bb', 'bbobjes'),
    ('jan.van.berg@example.org', 'jvb', 'jberg'),
    ('carlo@example.org', 'carlo', 'carlo2'),
    ('Mixed.Case@example.org', 'mc', 'mcase'),
    ('1abc@example.org', 'u1abc', 'u1abc2'),
])
def test_login_derivation_follows_the_adduser_rule(email, first, second):
    assert au.candidate_logins(email)[:2] == [first, second]


def test_login_derivation_skips_reserved_names():
    assert 'local' not in au.candidate_logins('local@example.org')
    assert au.candidate_logins('local@example.org')[0] == 'local2'
    with pytest.raises(AccountError):
        au.candidate_logins('...@example.org')


def test_display_name_from_email():
    assert au.display_name_from_email('jane.doe@example.org') == 'Jane Doe'
    assert au.display_name_from_email('carlo@example.org') == 'Carlo'


def test_reserved_logins_are_the_system_owners_and_the_actor_labels():
    assert artefacts.SYSTEM_OWNERS <= au.RESERVED_LOGINS
    assert {'local', 'internal', 'unknown', 'anonymous', 'migration'} <= au.RESERVED_LOGINS
    for name in au.RESERVED_LOGINS:
        with pytest.raises(AccountError) as caught:
            au.validate_login(name)
        assert caught.value.word == 'reserved_login'


@pytest.mark.parametrize('login', ['', 'Jd', '1ab', 'a b', 'a' * 33, 'ab;', None, 'é'])
def test_invalid_logins(login):
    with pytest.raises(AccountError) as caught:
        au.validate_login(login)
    assert caught.value.status == 422


@pytest.mark.parametrize('value', ['no-at-sign', 'a@b', 'a@b.c\nd', 'a\x00@b.org', 'x' * 200 + '@b.org', 3])
def test_invalid_emails(value):
    with pytest.raises(AccountError):
        au.validate_email(value)


@pytest.mark.parametrize('value', ['', '   ', 'a\nb', 'a b', 'x' * 201, None])
def test_invalid_display_names(value):
    with pytest.raises(AccountError):
        au.validate_display_name(value)


def test_known_groups_come_from_the_settings():
    cfg = {'library_upload_groups': ['admins'], 'datasets_upload_groups': ['Curators'],
           'artefacts_upload_groups': ['analysts'], 'collections_create_groups': [],
           'journal': {'triage_groups': ['triage']}}
    assert au.known_groups(cfg) == ['admins', 'analysts', 'curators', 'triage', 'users']
    assert au.known_groups({}) == ['admins', 'users']


def test_known_groups_of_the_default_config():
    import config
    assert set(au.known_groups(config.load_default_config())) >= {'admins', 'users', 'curators', 'analysts'}


# ── operations ────────────────────────────────────────────────────────────────

def _users():
    return {'boss': {'groups': ['admins'], 'email': 'boss@example.org', 'password': FAKE_HASH},
            'jd': {'groups': ['users', 'Legacy-Group'], 'email': 'jane.doe@example.org', 'password': FAKE_HASH}}


def test_add_user_defaults_and_refusals():
    users = _users()
    record = au.add_user(users, 'carlo', 'carlo@example.org', None, None, FAKE_HASH, known=['admins', 'users'])
    assert users['carlo'] == {'displayname': 'Carlo', 'password': FAKE_HASH, 'email': 'carlo@example.org',
                              'groups': ['users'], 'disabled': False}
    assert record['target'] == 'carlo' and record['changes']['password'] == 'set'
    assert FAKE_HASH not in json.dumps(record)
    with pytest.raises(AccountError) as caught:
        au.add_user(users, 'other', 'JANE.DOE@example.org', None, None, FAKE_HASH)
    assert (caught.value.status, caught.value.word, caught.value.extra) == (409, 'email_taken', {'login': 'jd'})
    with pytest.raises(AccountError) as caught:
        au.add_user(users, 'jd', 'john.doe@example.org', None, None, FAKE_HASH)
    assert caught.value.word == 'login_taken' and caught.value.extra == {'suggestion': 'jd2'}
    with pytest.raises(AccountError) as caught:
        au.add_user(users, 'kim', 'kim@example.org', None, ['users', 'wizards'], FAKE_HASH,
                    known=['admins', 'users'])
    assert caught.value.word == 'unknown_group' and caught.value.extra['valid'] == ['admins', 'users']
    with pytest.raises(AccountError):
        au.add_user(users, 'internal', 'kim@example.org', None, None, FAKE_HASH)


def test_groups_guard_self_demotion_and_the_last_admin():
    users = _users()
    with pytest.raises(AccountError) as caught:
        au.set_groups(users, 'boss', ['users'], actor='boss')
    assert caught.value.word == 'self_lockout'
    with pytest.raises(AccountError) as caught:
        au.set_groups(users, 'boss', ['users'], actor=None)
    assert (caught.value.status, caught.value.word) == (409, 'last_admin')
    assert users['boss']['groups'] == ['admins']          # a refused change leaves the entry as it was
    au.set_groups(users, 'jd', ['users', 'admins', 'Legacy-Group'], actor='boss', known=['admins', 'users'])
    record = au.set_groups(users, 'boss', ['users'], actor='jd', known=['admins', 'users'])
    assert record['changes'] == {'groups': [['admins'], ['users']]}


def test_unknown_groups_already_held_may_stay_or_go_but_not_be_added():
    users = _users()
    known = ['admins', 'users', 'curators']
    record = au.set_groups(users, 'jd', ['users', 'legacy-group', 'CURATORS'], known=known)
    assert users['jd']['groups'] == ['users', 'Legacy-Group', 'curators']
    assert record['changes']['groups'][1] == ['users', 'Legacy-Group', 'curators']
    au.set_groups(users, 'jd', ['users'], known=known)
    with pytest.raises(AccountError) as caught:
        au.set_groups(users, 'jd', ['users', 'Legacy-Group'], known=known)
    assert caught.value.word == 'unknown_group'
    with pytest.raises(AccountError) as caught:
        au.set_groups(users, 'jd', ['bad group'], known=None)
    assert caught.value.word == 'invalid_group'
    assert au.set_groups(users, 'jd', ['users'], known=known)['changes'] == {}


def test_disable_guards():
    users = _users()
    with pytest.raises(AccountError) as caught:
        au.set_disabled(users, 'boss', True, actor='boss')
    assert caught.value.word == 'self_lockout'
    with pytest.raises(AccountError) as caught:
        au.set_disabled(users, 'boss', True)
    assert caught.value.word == 'last_admin'
    assert not users['boss'].get('disabled')
    assert au.set_disabled(users, 'jd', True, actor='boss')['changes'] == {'disabled': [False, True]}
    assert au.set_disabled(users, 'jd', True, actor='boss')['changes'] == {}
    with pytest.raises(AccountError):
        au.set_disabled(users, 'jd', 'yes')
    with pytest.raises(AccountError) as caught:
        au.set_disabled(users, 'nobody', True)
    assert caught.value.status == 404


def test_a_disabled_admin_does_not_count_as_the_admin_that_stays():
    users = _users()
    users['jd']['groups'] = ['admins']
    users['jd']['disabled'] = True
    with pytest.raises(AccountError) as caught:
        au.set_groups(users, 'boss', ['users'])
    assert caught.value.word == 'last_admin'


def test_profile_changes():
    users = _users()
    record = au.set_profile(users, 'jd', displayname=' Jane D. ', email='jane@example.org')
    assert record['changes'] == {'displayname': ['', 'Jane D.'], 'email': ['jane.doe@example.org', 'jane@example.org']}
    with pytest.raises(AccountError) as caught:
        au.set_profile(users, 'jd', email='Boss@example.org')
    assert caught.value.word == 'email_taken'
    with pytest.raises(AccountError):
        au.set_profile(users, 'jd', displayname='a\x07b')


def test_passwords():
    password = au.generate_password()
    assert len(password) == 20 and password.isalnum()
    assert len({au.generate_password() for _ in range(50)}) == 50
    import bcrypt
    digest = au.hash_password(password, rounds=4)
    assert digest.startswith('$2b$04$') and bcrypt.checkpw(password.encode(), digest.encode())
    assert au.BCRYPT_ROUNDS == 12
    with pytest.raises(AccountError):
        au.hash_password('')


def test_rate_limiter():
    clock = [0.0]
    limiter = au.RateLimiter(2, 60, 'changes', clock=lambda: clock[0])
    limiter.check('boss')
    limiter.check('boss')
    with pytest.raises(AccountError) as caught:
        limiter.check('boss')
    assert caught.value.status == 429
    limiter.check('other')
    clock[0] = 61
    limiter.check('boss')


# ── the file ──────────────────────────────────────────────────────────────────

def test_read_never_returns_a_hash(users_file):
    records = users_file.read()
    assert [record['login'] for record in records] == ['boss', 'jd']
    assert all(set(record) == set(au.PUBLIC_FIELDS) for record in records)
    assert 'password' not in json.dumps(records) and '$2b$' not in json.dumps(records)
    assert records[1] == {'login': 'jd', 'displayname': 'Jane Doe', 'email': 'jane.doe@example.org',
                          'groups': ['users', 'Legacy-Group'], 'disabled': False}


def test_change_keeps_the_formatting_and_audits(users_file):
    record = users_file.change(lambda users: au.set_groups(users, 'jd', ['users', 'curators']), 'boss', 'web')
    text = users_file.path.read_text()
    assert text.startswith('# site users, edited by hand once\n')
    assert '# keeps this comment' in text
    assert '"$2b$12$bosshash' in text                          # quotes kept
    assert users_file.get('jd')['groups'] == ['users', 'curators']
    assert os.stat(users_file.path).st_mode & 0o777 == 0o600
    lines = _audit_lines(users_file)
    assert lines == [{'time': lines[0]['time'], 'actor': 'boss', 'source': 'web', 'action': 'groups',
                      'target': 'jd', 'changes': {'groups': [['users', 'Legacy-Group'], ['users', 'curators']]}}]
    assert os.stat(users_file.audit_log).st_mode & 0o777 == 0o600
    assert record['changes']


def test_a_change_without_effect_writes_nothing(users_file):
    before = os.stat(users_file.path)
    users_file.change(lambda users: au.set_disabled(users, 'jd', False), 'boss', 'web')
    after = os.stat(users_file.path)
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert _audit_lines(users_file) == []


def test_a_refused_change_writes_nothing(users_file):
    before = users_file.path.read_bytes()
    with pytest.raises(AccountError):
        users_file.change(lambda users: au.set_disabled(users, 'boss', True, actor='boss'), 'boss', 'web')
    assert users_file.path.read_bytes() == before and _audit_lines(users_file) == []


def test_password_reset_audit_has_no_secret(users_file):
    digest = au.hash_password('Plaintext-Secret-1', rounds=4)
    users_file.change(lambda users: au.set_password_hash(users, 'jd', digest), 'boss', 'web')
    log = users_file.audit_log.read_text()
    assert 'Plaintext-Secret-1' not in log and digest not in log and '"password": "reset"' in log
    assert users_file.has_hash('jd', digest)


def _authelia_writes(path: Path, login: str = 'boss') -> None:
    """What Authelia does when a user changes a password: rewrite the file from its own copy."""
    import yaml
    doc = yaml.safe_load(path.read_text())
    doc['users'][login]['password'] = '$argon2id$v=19$m=65536,t=3,p=4$changedbyauthelia'
    tmp = path.with_name('authelia.tmp')
    tmp.write_text(yaml.safe_dump(doc))
    os.replace(tmp, path)


def test_recheck_reapplies_after_another_writer(users_file, monkeypatch):
    calls = []

    def hook(path):
        if not calls:
            _authelia_writes(path)
        calls.append(path)

    monkeypatch.setattr(au.UsersFile, '_before_replace', staticmethod(hook))
    users_file.change(lambda users: au.set_groups(users, 'jd', ['users', 'curators']), 'boss', 'web')
    assert len(calls) == 2                        # written once, found replaced, applied again
    assert users_file.has_hash('boss', '$argon2id$v=19$m=65536,t=3,p=4$changedbyauthelia')   # Authelia's survives
    assert users_file.get('jd')['groups'] == ['users', 'curators']                          # ours too
    assert len(_audit_lines(users_file)) == 1


def test_recheck_gives_up_after_three_attempts(users_file, monkeypatch):
    monkeypatch.setattr(au.UsersFile, '_before_replace', staticmethod(_authelia_writes))
    with pytest.raises(AccountError) as caught:
        users_file.change(lambda users: au.set_groups(users, 'jd', ['users']), 'boss', 'web')
    assert (caught.value.status, caught.value.word) == (409, 'concurrent_change')
    assert users_file.get('jd')['groups'] == ['users', 'Legacy-Group']
    assert not list(users_file.path.parent.glob('.*.tmp'))


def _add_many(path: str, prefix: str, count: int) -> None:
    users_file = au.UsersFile(Path(path))
    for number in range(count):
        users_file.change(lambda users, n=number: au.add_user(users, f"{prefix}{n}", f"{prefix}{n}@example.org",
                                                               None, None, FAKE_HASH), 'test', 'cli')


def test_lock_serialises_two_processes(users_file):
    context = multiprocessing.get_context('fork')
    workers = [context.Process(target=_add_many, args=(str(users_file.path), prefix, 15)) for prefix in ('pa', 'pb')]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    logins = {record['login'] for record in users_file.read()}
    assert {f"pa{n}" for n in range(15)} | {f"pb{n}" for n in range(15)} <= logins


def _hold_lock(path: str, seconds: float, ready) -> None:
    import fcntl
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    ready.set()
    time.sleep(seconds)
    os.close(fd)


def test_a_held_lock_is_waited_for_then_reported_busy(users_file):
    context = multiprocessing.get_context('fork')
    ready = context.Event()
    holder = context.Process(target=_hold_lock, args=(str(users_file.lock_path), 1.5, ready))
    holder.start()
    assert ready.wait(10)
    quick = au.UsersFile(users_file.path, lock_timeout=0.2)
    with pytest.raises(AccountError) as caught:
        quick.change(lambda users: au.set_groups(users, 'jd', ['users']), 'boss', 'web')
    assert (caught.value.status, caught.value.word) == (503, 'busy')
    patient = au.UsersFile(users_file.path, lock_timeout=10)
    patient.change(lambda users: au.set_groups(users, 'jd', ['users']), 'boss', 'web')
    holder.join(10)
    assert users_file.get('jd')['groups'] == ['users']


def test_create_a_missing_file_only_when_asked(tmp_path):
    users_file = au.UsersFile(tmp_path / 'users_database.yml')
    with pytest.raises(AccountError) as caught:
        users_file.read()
    assert caught.value.word == 'no_users_file'
    with pytest.raises(AccountError):
        users_file.change(lambda users: au.add_user(users, 'boss', 'boss@example.org', None, ['admins'],
                                                     FAKE_HASH), 'operator', 'ant-stack')
    users_file.change(lambda users: au.add_user(users, 'boss', 'boss@example.org', None, ['admins'], FAKE_HASH),
                      'operator', 'ant-stack', create=True)
    assert users_file.read()[0]['groups'] == ['admins']


def test_unknown_audit_source_is_a_programming_error(users_file):
    with pytest.raises(ValueError):
        users_file.change(lambda users: {'changes': {}}, 'boss', 'mcp')


def test_default_audit_log_location(tmp_path):
    stack_layout = tmp_path / 'state' / 'authelia' / 'users' / 'users_database.yml'
    assert au.default_audit_log(stack_layout) == tmp_path / 'state' / 'accounts' / 'audit.log'
    assert au.default_audit_log(tmp_path / 'x.yml', tmp_path / 'st') == tmp_path / 'st' / 'accounts' / 'audit.log'
    assert au.default_audit_log(tmp_path / 'x.yml') is None


@pytest.mark.parametrize('text', [
    'users:\n  boss: {displayname: "unclosed\n',                          # YAML syntax error
    'users:\n  boss:\n    groups: [admins\n',                             # unclosed flow sequence
    'users:\n  boss: {email: a@b.org}\n  boss: {email: c@d.org}\n',     # duplicate key
    'users:\n  boss: just-a-string\n',                                    # entry that is not a mapping
    'users:\n  boss:\n    - admins\n',                                    # entry that is a list
    'users:\n  boss: 42\n',
])
def test_a_broken_users_file_is_503_bad_users_file(tmp_path, text):
    path = tmp_path / 'users_database.yml'
    path.write_text(text)
    users_file = au.UsersFile(path, audit_log=tmp_path / 'audit.log')
    calls = [users_file.read, lambda: users_file.get('boss'),
             lambda: users_file.change(lambda users: au.set_disabled(users, 'boss', True), 'cli', 'cli'),
             lambda: users_file.change(lambda users: au.add_user(users, 'kim', 'kim@example.org', None, None,
                                                                 FAKE_HASH), 'cli', 'cli')]
    for call in calls:
        with pytest.raises(AccountError) as caught:
            call()
        assert (caught.value.status, caught.value.word) == (503, 'bad_users_file')
    assert path.read_text() == text and not (tmp_path / 'audit.log').exists()
    assert users_file.verify('boss', {'disabled': False}) is False
    assert users_file.has_hash('boss', FAKE_HASH) is False


@pytest.mark.parametrize('word', ['y', 'n', 'yes', 'no', 'on', 'off', 'true', 'false', 'null'])
def test_yaml_boolean_and_null_words_are_reserved_logins(word):
    # A YAML 1.1 reader (Authelia's own, or a tool's) turns these unquoted keys into true, false or null.
    for login in (word, word.upper(), word.capitalize()):
        with pytest.raises(AccountError) as caught:
            au.validate_login(login)
        assert caught.value.status == 422
    with pytest.raises(AccountError) as caught:
        au.add_user({}, word, 'kim@example.org', None, None, FAKE_HASH)
    assert caught.value.word == 'reserved_login'
    assert word not in au.candidate_logins(f"{word}@example.org")
    assert au.suggest_login({}, f"{word}@example.org") != word


def test_login_derivation_skips_yaml_words():
    assert au.candidate_logins('yes@example.org')[0] == 'yes2'
    assert au.candidate_logins('nina.olsen@example.org')[0] == 'nolsen'     # the initials would be "no"


INVISIBLE = ['\u202a', '\u202b', '\u202c', '\u202d', '\u202e', '\u2066', '\u2067', '\u2068', '\u2069',
             '\u200b', '\u200c', '\u200d', '\u200e', '\u200f', '\ufeff']


@pytest.mark.parametrize('char', INVISIBLE)
def test_display_names_refuse_bidi_and_zero_width_characters(char):
    # "Jane \u202eeod" shows as "Jane doe" reversed; a zero-width space makes two names look the same.
    for name in (f"Jane{char} Doe", f"{char}Jane Doe", f"Jane Doe{char}x"):
        with pytest.raises(AccountError) as caught:
            au.validate_display_name(name)
        assert caught.value.word == 'invalid_displayname'
    users = _users()
    with pytest.raises(AccountError):
        au.set_profile(users, 'jd', displayname=f"Jane{char} Doe")
    with pytest.raises(AccountError):
        au.add_user(users, 'kim', 'kim@example.org', f"Kim{char}", None, FAKE_HASH)
    with pytest.raises(AccountError):
        au.validate_email(f"kim{char}@example.org")


@pytest.mark.parametrize('value', [
    'a,b@example.org', 'a@example.org,b@evil.org', '<a@example.org>', 'Jane <jd@example.org>',
    '"a"@example.org', 'a@exa"mple.org', 'a b@example.org', 'a@example.org b', 'a\t@example.org',
    'a@example .org', 'a@example.org>',
])
def test_emails_refuse_commas_brackets_quotes_and_whitespace(value):
    with pytest.raises(AccountError) as caught:
        au.validate_email(value)
    assert caught.value.word == 'invalid_email'


def test_ordinary_names_and_addresses_still_pass():
    assert au.validate_display_name('  Zoë Ångström-Dupont (lab) ') == 'Zoë Ångström-Dupont (lab)'
    assert au.validate_display_name('محمد') == 'محمد'
    assert au.validate_email(' first.last+tag@sub.example.org ') == 'first.last+tag@sub.example.org'


def test_a_failed_audit_write_after_the_rename_is_logged_not_raised(tmp_path, caplog):
    # The rename has happened: raising now would make the service answer 500 and lose a generated password
    # whose hash is already in the file. The change is returned and the failure is logged at ERROR.
    path = tmp_path / 'users_database.yml'
    path.write_text(USERS_YAML)
    blocker = tmp_path / 'not-a-folder'
    blocker.write_text('a file where the audit folder should be')
    users_file = au.UsersFile(path, audit_log=blocker / 'audit.log')
    caplog.set_level('ERROR', logger='authelia_users')
    record = users_file.change(lambda users: au.set_password_hash(users, 'jd', FAKE_HASH), 'boss', 'web')
    assert record['changes'] == {'password': 'reset'}
    assert users_file.has_hash('jd', FAKE_HASH)
    errors = [entry for entry in caplog.records if entry.levelname == 'ERROR']
    assert errors and 'audit line not written' in errors[0].getMessage()
    assert FAKE_HASH not in caplog.text
