"""bin/api/ant-accounts: the service behind the admin page for local Authelia accounts
(doc/DESIGN_user_admin.md section 6.2). Synthetic users files only.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import authelia_users as au

pytest.importorskip('bcrypt')
pytest.importorskip('ruamel.yaml')

REPO = Path(__file__).resolve().parent.parent
SECRET = 'accounts-test-secret'
USERS = """\
users:
  boss:
    displayname: Boss
    password: "$2b$12$bosshashbosshashbosshashbosshashbosshashbosshashbossh"
    email: boss@example.org
    groups: [admins, users]
  jd:
    displayname: Jane Doe
    password: "$2b$12$janehashjanehashjanehashjanehashjanehashjanehashjaneh"
    email: jane.doe@example.org
    groups: [users]
"""
GROUPS = ['admins', 'analysts', 'curators', 'users']


def _load():
    loader = importlib.machinery.SourceFileLoader('ant_accounts_under_test', str(REPO / 'bin' / 'api' / 'ant-accounts'))
    spec = importlib.util.spec_from_loader('ant_accounts_under_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def service():
    return _load()


@pytest.fixture
def fast_bcrypt(monkeypatch):
    real = au.hash_password
    monkeypatch.setattr(au, 'hash_password', lambda plaintext, rounds=4: real(plaintext, rounds=4))


@pytest.fixture
def setup(tmp_path, service, fast_bcrypt):
    path = tmp_path / 'users' / 'users_database.yml'
    path.parent.mkdir()
    path.write_text(USERS)
    users_file = au.UsersFile(path, audit_log=tmp_path / 'accounts' / 'audit.log')
    clock = [1000.0]
    app = service.create_app(users_file, SECRET, GROUPS, verify_delay=0, clock=lambda: clock[0])
    client = TestClient(app)
    client.users_file = users_file
    client.clock = clock
    return client


def _h(actor='boss', secret=SECRET):
    headers = {'X-Anthive-Actor': actor} if actor is not None else {}
    if secret is not None:
        headers['X-Anthive-Accounts'] = secret
    return headers


def _audit(client):
    return [json.loads(line) for line in client.users_file.audit_log.read_text().splitlines()]


def test_health_needs_no_secret(setup):
    assert setup.get('/health').json() == {'status': 'ok', 'users_file': True}


@pytest.mark.parametrize('headers', [
    {}, {'X-Anthive-Actor': 'boss'}, _h(secret='wrong'), _h(secret=SECRET + 'x'),
    {'X-Anthive-Actor': 'boss', 'X-Anthive-Accounts': 'é'.encode('utf-8')},
])
def test_every_route_needs_the_secret(setup, headers):
    for method, path in (('get', '/users'), ('get', '/groups'), ('post', '/users'), ('patch', '/users/jd'),
                         ('post', '/users/jd/password')):
        response = getattr(setup, method)(path, headers=headers)
        assert response.status_code == 401, (method, path)
        assert response.json()['error'] == 'unauthorized'


@pytest.mark.parametrize('actor', [None, '', 'internal', 'local', 'a\x07b', 'a,b'])
def test_every_call_names_a_real_actor(setup, actor):
    response = setup.get('/users', headers=_h(actor=actor))
    assert response.status_code == 403 and response.json()['error'] == 'no_actor'


def test_list_has_no_hash(setup):
    body = setup.get('/users', headers=_h()).json()
    assert [user['login'] for user in body['users']] == ['boss', 'jd']
    assert body['groups'] == GROUPS and body['enabled_admins'] == 1
    assert '$2b$' not in json.dumps(body) and 'password' not in json.dumps(body)
    assert setup.get('/groups', headers=_h()).json() == {'groups': GROUPS}


def test_add_returns_the_password_once(setup, caplog):
    caplog.set_level(logging.DEBUG)
    response = setup.post('/users', headers=_h(), json={'email': 'carlo.rossi@example.org', 'groups': ['curators']})
    assert response.status_code == 201, response.text
    assert response.headers['cache-control'] == 'no-store'
    body = response.json()
    password = body['password']
    assert len(password) == 20 and password.isalnum() and body['verified'] is True
    assert body['user'] == {'login': 'cr', 'displayname': 'Carlo Rossi', 'email': 'carlo.rossi@example.org',
                            'groups': ['curators'], 'disabled': False}
    listing = setup.get('/users', headers=_h()).text
    assert password not in listing and '$2b$' not in listing
    assert password not in caplog.text
    (line,) = _audit(setup)
    assert (line['actor'], line['source'], line['action'], line['target']) == ('boss', 'web', 'add', 'cr')
    assert password not in json.dumps(line)


def test_add_refusals(setup):
    taken = setup.post('/users', headers=_h(), json={'email': 'jo.doe@example.org'})        # jd is Jane's
    assert taken.status_code == 409 and taken.json() == {
        'error': 'login_taken', 'detail': "the login 'jd' is taken", 'suggestion': 'jd2'}
    assert setup.post('/users', headers=_h(), json={'email': 'jo.doe@example.org', 'login': 'jd2'}).status_code == 201
    same = setup.post('/users', headers=_h(), json={'email': 'JANE.DOE@example.org', 'login': 'other'})
    assert same.status_code == 409 and same.json()['login'] == 'jd'
    unknown = setup.post('/users', headers=_h(), json={'email': 'kim@example.org', 'groups': ['wizards']})
    assert unknown.status_code == 422 and unknown.json()['valid'] == GROUPS
    reserved = setup.post('/users', headers=_h(), json={'email': 'kim@example.org', 'login': 'anonymous'})
    assert reserved.status_code == 422 and reserved.json()['error'] == 'reserved_login'
    extra = setup.post('/users', headers=_h(), json={'email': 'kim@example.org', 'password': 'mine'})
    assert extra.status_code == 422 and extra.json()['error'] == 'invalid_request'


def test_patch_guards(setup):
    me = setup.patch('/users/boss', headers=_h(), json={'groups': ['users']})
    assert me.status_code == 409 and me.json()['error'] == 'self_lockout'
    me = setup.patch('/users/boss', headers=_h(), json={'disabled': True})
    assert me.status_code == 409 and me.json()['error'] == 'self_lockout'
    other = setup.patch('/users/boss', headers=_h('jd'), json={'disabled': True})     # jd is no admin
    assert other.status_code == 403 and other.json()['error'] == 'not_admin'
    assert setup.patch('/users/jd', headers=_h(), json={}).json()['error'] == 'nothing_to_change'
    assert setup.patch('/users/nobody', headers=_h(), json={'disabled': True}).status_code == 404
    assert setup.patch('/users/jd', headers=_h(), json={'groups': ['users', 'wizards']}).status_code == 422
    assert setup.patch('/users/jd', headers=_h(), json={'email': 'boss@example.org'}).status_code == 409


def test_patch_changes_and_audits(setup):
    response = setup.patch('/users/jd', headers=_h(), json={
        'groups': ['users', 'curators'], 'displayname': 'Jane D.', 'email': 'jane@example.org', 'disabled': True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['user'] == {'login': 'jd', 'displayname': 'Jane D.', 'email': 'jane@example.org',
                            'groups': ['users', 'curators'], 'disabled': True}
    assert body['verified'] is True and set(body['changes']) == {'groups', 'displayname', 'email', 'disabled'}
    (line,) = _audit(setup)
    assert line['changes']['email'] == ['jane.doe@example.org', 'jane@example.org']


def test_password_reset(setup, caplog):
    caplog.set_level(logging.DEBUG)
    response = setup.post('/users/jd/password', headers=_h())
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    password = response.json()['password']
    import bcrypt
    import yaml
    digest = yaml.safe_load(setup.users_file.path.read_text())['users']['jd']['password']
    assert bcrypt.checkpw(password.encode(), digest.encode())
    assert password not in caplog.text and digest not in caplog.text
    log_text = setup.users_file.audit_log.read_text()
    assert password not in log_text and digest not in log_text and '"password": "reset"' in log_text
    assert setup.post('/users/nobody/password', headers=_h()).status_code == 404


def test_rate_limits(setup):
    setup.users_file.path.write_text(USERS.replace('groups: [users]', 'groups: [admins, users]'))   # jd admin too
    for number in range(30):
        assert setup.patch('/users/jd', headers=_h(), json={'displayname': f"Jane {number}"}).status_code == 200
    limited = setup.patch('/users/jd', headers=_h(), json={'displayname': 'Jane'})
    assert limited.status_code == 429 and limited.json()['error'] == 'rate_limited'
    assert setup.patch('/users/boss', headers=_h('jd'), json={'displayname': 'B'}).status_code == 200   # per actor
    setup.clock[0] += 61
    for _ in range(10):
        assert setup.post('/users/jd/password', headers=_h()).status_code == 200
    assert setup.post('/users/jd/password', headers=_h()).status_code == 429
    setup.clock[0] += 3601
    assert setup.post('/users/jd/password', headers=_h()).status_code == 200


def _make(client, login, **fields):
    path = client.users_file.path
    text = path.read_text()
    import yaml
    doc = yaml.safe_load(text)
    doc['users'][login].update(fields)
    path.write_text(yaml.safe_dump(doc))


@pytest.mark.parametrize('demotion', [{'disabled': True}, {'groups': ['users']}, None])
def test_actor_must_be_an_enabled_admin_in_the_file(setup, demotion):
    # B (deputy) was an admin when Authelia cached the session; then deputy is disabled, loses admins, or is
    # removed from the file. Until Authelia refreshes, ant-serve still sends deputy as an admin: every call
    # that reads or writes the file must refuse it, and nothing may be written.
    setup.users_file.path.write_text(USERS + '''  deputy:
    displayname: Deputy
    password: "$2b$12$deputyhashdeputyhashdeputyhashdeputyhashdeputyhashdepu"
    email: deputy@example.org
    groups: [admins]
''')
    assert setup.get('/users', headers=_h('deputy')).status_code == 200
    if demotion is None:
        import yaml
        doc = yaml.safe_load(setup.users_file.path.read_text())
        del doc['users']['deputy']
        setup.users_file.path.write_text(yaml.safe_dump(doc))
    else:
        _make(setup, 'deputy', **demotion)
    before = setup.users_file.path.read_bytes()
    calls = [('get', '/users', None),
             ('post', '/users', {'email': 'b2@example.org', 'login': 'b2', 'groups': ['admins']}),
             ('patch', '/users/jd', {'groups': ['admins', 'users']}),
             ('patch', '/users/deputy', {'disabled': False, 'groups': ['admins']}),
             ('post', '/users/jd/password', None)]
    for method, path, body in calls:
        kwargs = {'json': body} if body is not None else {}
        response = getattr(setup, method)(path, headers=_h('deputy'), **kwargs)
        if demotion is None and path == '/users/deputy':
            assert response.status_code in (403, 404), (path, response.status_code)
            continue
        assert response.status_code == 403, (method, path, response.status_code, response.text)
        assert response.json()['error'] == 'not_admin'
        assert 'password' not in response.json()
    assert setup.users_file.path.read_bytes() == before                 # nothing written
    assert not setup.users_file.audit_log.exists()
    assert setup.post('/users', headers=_h('boss'), json={'email': 'b2@example.org'}).status_code == 201


def test_verified_false_when_authelia_writes_over_the_change(tmp_path, service, fast_bcrypt, monkeypatch):
    path = tmp_path / 'users_database.yml'
    path.write_text(USERS)
    users_file = au.UsersFile(path)
    app = service.create_app(users_file, SECRET, GROUPS, verify_delay=0.01)
    monkeypatch.setattr(service.time, 'sleep', lambda seconds: path.write_text(USERS))   # Authelia's stale copy
    response = TestClient(app).patch('/users/jd', headers=_h(), json={'groups': ['users', 'curators']})
    assert response.status_code == 200 and response.json()['verified'] is False


def test_errors_are_json(setup):
    response = setup.patch('/users/jd', headers=_h(), content=b'not json')
    assert response.status_code == 422 and response.json()['error'] == 'invalid_request'


@pytest.mark.parametrize('text', ['users:\n  boss: {displayname: "unclosed\n', 'users:\n  boss: oops\n'])
def test_a_broken_users_file_answers_503_not_500(setup, text):
    setup.users_file.path.write_text(text)
    for method, path, body in (('get', '/users', None), ('post', '/users', {'email': 'kim@example.org'}),
                               ('patch', '/users/jd', {'disabled': True}), ('post', '/users/jd/password', None)):
        kwargs = {'json': body} if body is not None else {}
        response = getattr(setup, method)(path, headers=_h(), **kwargs)
        assert response.status_code == 503, (method, path, response.status_code, response.text)
        assert response.json()['error'] == 'bad_users_file'


def test_a_failed_audit_write_still_returns_the_new_password(tmp_path, service, fast_bcrypt):
    path = tmp_path / 'users_database.yml'
    path.write_text(USERS)
    blocker = tmp_path / 'accounts'
    blocker.write_text('a file where the audit folder should be')
    users_file = au.UsersFile(path, audit_log=blocker / 'audit.log')
    client = TestClient(service.create_app(users_file, SECRET, GROUPS, verify_delay=0))
    response = client.post('/users/jd/password', headers=_h())
    assert response.status_code == 200, response.text
    password = response.json()['password']
    import bcrypt
    import yaml
    digest = yaml.safe_load(path.read_text())['users']['jd']['password']
    assert bcrypt.checkpw(password.encode(), digest.encode())
    added = client.post('/users', headers=_h(), json={'email': 'kim@example.org'})
    assert added.status_code == 201 and added.json()['password']
