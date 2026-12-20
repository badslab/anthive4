"""Web UI of the multi-bucket design, second round: the "from <site>" and "unavailable" badges on every list of
datasets (search, browse lists, collection cards, gene view dataset names), the closed "left out" note on pages that
combine datasets, and the admin-only count on the about page. ant-serve is faked in process."""
from __future__ import annotations

import copy
import json
import re

import pytest

from tests.test_web_browser import _DATABASES, _all_facets_visible, _fake_api_get, browser  # noqa: F401
from tests.test_web_dataset_status import _make_client, _status_databases, _status_info

ADMIN = {'Remote-User': 'mf', 'Remote-Groups': 'admins'}
USER = {'Remote-User': 'ann', 'Remote-Groups': 'users'}
SKIPPED = ['GroupA/ds2', 'GroupB/ds3']
COPY = {'served_from': {'site': 'intern'}}
GONE = {'served_from': {'site': 'intern'}, 'available': False, 'unavailable_reason': 'unreachable'}


def _client(monkeypatch, overrides=None, databases=None):
    """A test client whose API answers come from `overrides` (path prefix to payload), else the shared fake."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def fake(api_url, path, **kwargs):
        for prefix, payload in (overrides or {}).items():
            if path == prefix or path.startswith(prefix + '?'):
                return copy.deepcopy(payload)
        if path == '/databases' and databases is not None:
            return {'databases': databases}
        return _fake_api_get(api_url, path, **kwargs)

    monkeypatch.setattr(browser, '_api_get', fake)
    app = FastAPI()
    app.state.api_url = 'http://testapi'
    app.state.reports = []
    app.state.genesets_available = True
    app.include_router(browser.router)
    return TestClient(app)


def _copied_databases():
    databases = _status_databases()
    databases[0].update(COPY)
    databases[1].update(GONE)
    return databases


def _markup(html: str) -> str:
    """The page without its scripts, so a test sees only what the server drew."""
    return re.sub(r'<script.*?</script>', '', html, flags=re.S)


# -- helpers ------------------------------------------------------------------

def test_skipped_ids_reads_only_a_list():
    assert browser.skipped_ids({'skipped_unavailable': ['A/x', 3]}) == ['A/x', '3']
    assert browser.skipped_ids({'skipped_unavailable': 'A/x'}) == []
    assert browser.skipped_ids({}) == [] and browser.skipped_ids(None) == [] and browser.skipped_ids([1]) == []


def test_collection_status_counts_copies_and_unavailable_datasets():
    status = browser.collection_status(_copied_databases()[:2])
    assert status['copied_sites'] == ['intern'] and status['n_unavailable'] == 1
    own = browser.collection_status(_status_databases())
    assert own['copied_sites'] == [] and own['n_unavailable'] == 0


@pytest.mark.parametrize('sites, label', [([], ''), (['intern'], 'intern'), (['a', 'b'], '2 sites')])
def test_collection_source_names_one_site_or_counts_them(sites, label):
    source = browser.collection_source({'copied_sites': sites, 'n_unavailable': 2})
    assert source['site'] == label and source['n_unavailable'] == 2
    assert (not sites) == (source['site_tip'] == '')


def test_view_db_map_marks_copied_datasets(monkeypatch):
    monkeypatch.setattr(browser, '_all_databases', lambda api_url: _copied_databases())
    view = browser._view_db_map('http://testapi')
    assert view['GroupA/ds1']['from_site'] == 'intern' and view['GroupB/ds3']['from_site'] == ''


# -- dataset rows -------------------------------------------------------------

def test_search_dataset_rows_carry_the_badges(monkeypatch):
    rows = [{'db_id': 'A/x', 'group_id': 'A', 'file_id': 'x', 'title': 'X', **COPY},
            {'db_id': 'A/y', 'group_id': 'A', 'file_id': 'y', 'title': 'Y', **GONE},
            {'db_id': 'A/z', 'group_id': 'A', 'file_id': 'z', 'title': 'Z', 'available': True}]
    shaped = browser._search_rows('datasets', {'datasets': rows})
    assert shaped[0]['source']['site'] == 'intern' and shaped[0]['source']['available'] is True
    assert shaped[1]['source']['available'] is False and shaped[1]['source']['unavailable_reason'] == 'unreachable'
    assert shaped[2]['source']['site'] == '' and shaped[2]['source']['available'] is True


def test_search_page_shows_the_badges_without_a_tier(monkeypatch):
    result = {'words': ['microglia'], 'n_datasets': 3, 'n_collections': 0, 'datasets': [
        {'db_id': 'A/x', 'group_id': 'A', 'file_id': 'x', 'title': 'Copied one', **COPY},
        {'db_id': 'A/y', 'group_id': 'A', 'file_id': 'y', 'title': 'Gone one', **GONE},
        {'db_id': 'A/z', 'group_id': 'A', 'file_id': 'z', 'title': 'Own one'}]}
    html = _client(monkeypatch, {'/search': result}).get('/search?q=microglia').text
    section = html[html.index('id="search-datasets"'):]
    items = section.split('<li>')[1:]
    assert 'src-badge src-sm' in items[0] and '>from intern<' in items[0] and 'na-badge' not in items[0]
    assert 'na-badge na-sm' in items[1] and '>unavailable<' in items[1]
    assert 'src-badge' not in items[2] and 'na-badge' not in items[2] and 'fd-status' not in items[2]
    assert 'data-help-topic="copied-datasets"' in items[0]


def test_browse_rows_render_the_badges():
    import catalog_search
    macro = browser.templates.env.get_template('_front_door.html').module.fd_dataset_row
    base = {'id': 'A/x', 'title': 'X', 'collection': {'title': 'A'}}
    html = str(macro({**catalog_search.dataset_row({**base, **GONE}), 'href': '/browse/A/x',
                      'source': browser.copied_source({**base, **GONE})}))
    assert '>from intern<' in html and '>unavailable<' in html
    plain = str(macro({**catalog_search.dataset_row(base), 'href': '/browse/A/x',
                       'source': browser.copied_source(base)}))
    assert 'src-badge' not in plain and 'na-badge' not in plain and 'fd-status' not in plain


def test_disease_list_page_badges_a_copied_dataset(monkeypatch):
    databases = _status_databases()
    for db in databases:
        db['disease'] = 'Alzheimer disease'
    databases[1].update(GONE)
    html = _client(monkeypatch, databases=databases).get('/diseases/alzheimer disease').text
    assert html.count('na-badge') >= 1 and '>unavailable<' in html


def test_collection_cards_show_one_quiet_badge_and_a_count(monkeypatch):
    html = _client(monkeypatch, databases=_copied_databases()).get('/collections?all=1').text
    cards = html[html.index('id="cat-list"'):html.index('id="cat-empty"')]
    assert '>from intern<' in cards and '>1 unavailable<' in cards
    own = _client(monkeypatch).get('/collections?all=1').text
    assert 'src-badge src-sm' not in own[own.index('id="cat-list"'):own.index('id="cat-empty"')]
    assert 'na-badge na-sm' not in own[own.index('id="cat-list"'):own.index('id="cat-empty"')]


def test_gene_page_dataset_names_have_the_source_script():
    text = open(browser.__file__.replace('browser.py', 'templates/_views.html'), encoding='utf-8').read()
    ds_name = text[text.index('function dsName('):text.index('var cardsReady')]
    assert 'window.antTier.source(db.from_site' in ds_name
    assert 'from_site' in text[text.index('function cardHtml('):text.index('function dsName(')]


# -- the left-out note --------------------------------------------------------

def test_skipped_note_macro_is_closed_and_plain():
    macros = browser.templates.env.get_template('_macros.html').module
    html = str(macros.skipped_note(['A/x', 'B/y']))
    assert '2 datasets were left out because their data cannot be read right now' in html
    assert '<details class="skip-note" id="skipped-note">' in html and 'open' not in html.split('>')[0]
    assert 'href="/browse/A/x"' in html and 'href="/help#copied-datasets"' in html
    assert '—' not in html
    one = str(macros.skipped_note(['A/x']))
    assert '1 dataset was left out because its data cannot be read right now' in one
    assert str(macros.skipped_note([])) == '' and str(macros.skipped_note(None)) == ''


def test_skip_slot_carries_the_server_ids_for_the_script():
    macros = browser.templates.env.get_template('_macros.html').module
    html = str(macros.skip_slot(['A/x']))
    assert 'data-skip-slot' in html and json.loads(re.search(r'data-skip-ids="([^"]*)"', html).group(1)
                                                   .replace('&#34;', '"')) == ['A/x']
    assert str(macros.skip_slot([])) == '<div data-skip-slot></div>'


def test_facets_page_notes_the_left_out_datasets(monkeypatch):
    payload = _fake_api_get('x', '/facets')
    html = _markup(_client(monkeypatch, {'/facets': {**payload, 'skipped_unavailable': SKIPPED}}).get('/facets').text)
    assert 'id="skipped-note"' in html and '2 datasets were left out' in html and 'href="/browse/GroupB/ds3"' in html
    assert 'id="skipped-note"' not in _markup(_client(monkeypatch).get('/facets').text)


def test_facet_page_notes_the_left_out_datasets(monkeypatch):
    payload = _fake_api_get('x', '/facets/ant_disease')
    html = _markup(_client(monkeypatch, {'/facets/ant_disease': {**payload, 'skipped_unavailable': ['GroupA/ds2']}}
                           ).get('/facets/ant_disease').text)
    assert 'data-skip-slot data-skip-ids' in html and '1 dataset was left out because its data cannot' in html
    assert 'data-skip-ids' not in _markup(_client(monkeypatch).get('/facets/ant_disease').text)


def test_effects_table_fragment_hands_the_ids_to_the_page(monkeypatch):
    payload = _fake_api_get('x', '/facets/ant_disease/tests')
    html = _client(monkeypatch, {'/facets/ant_disease/tests': {**payload, 'skipped_unavailable': SKIPPED}}
                   ).get('/facets/ant_disease/effects-table').text
    assert 'data-skip-ids' in html and 'GroupB/ds3' in html
    assert 'data-skip-ids' not in _client(monkeypatch).get('/facets/ant_disease/effects-table').text
    page = _client(monkeypatch).get('/facets/ant_disease').text
    assert 'window.antSkipped.add(JSON.parse(skipMarker' in page


def test_donor_groups_note_per_group(monkeypatch):
    payload = {'groups': [
        {'donor_group': 'g1', 'n_datasets': 2, 'n_primary': 2, 'n_reanalysis': 0, 'n_unresolved': 0, 'n_cells': 5,
         'has_donor_uid': False, 'datasets': [{'db_id': 'A/x', 'designation': 'primary', 'n_cells': 5, 'title': 'X'}],
         'donors': {'n_donors': 3, 'skipped_unavailable': ['A/y']}},
        {'donor_group': 'g2', 'n_datasets': 1, 'n_primary': 1, 'n_reanalysis': 0, 'n_unresolved': 0, 'n_cells': 5,
         'has_donor_uid': False, 'datasets': [], 'donors': {'n_donors': 1, 'skipped_unavailable': []}}],
        'n_ungrouped': 0}
    html = _markup(_client(monkeypatch, {'/donor-groups': payload}).get('/donor-groups').text)
    assert html.count('class="skip-note"') == 1 and 'id="skipped-note-g1"' in html
    assert '1 dataset was left out' in html


@pytest.mark.parametrize('path, hook', [
    ('/genes/TREM2', 'window.antSkipped.add(data && data.skipped_unavailable)'),
    ('/genes/APOE,TREM2', 'window.antSkipped.add(data && data.skipped_unavailable)'),
    ('/genesets/variability', 'window.antSkipped.add(d.skipped_unavailable)'),
])
def test_pages_that_fetch_cross_dataset_answers_have_the_note_hook_and_slot(client_default, path, hook):
    html = client_default.get(path).text
    assert 'data-skip-slot' in html and hook in html and 'id="ant-skipped"' in html


def test_view_scripts_pass_every_answer_to_the_note():
    templates_dir = browser.__file__.replace('browser.py', 'templates/')
    views = open(templates_dir + '_views.html', encoding='utf-8').read()
    assert 'window.antSkipped.add(body && body.skipped_unavailable)' in views[views.index('function getJson'):]
    effects = open(templates_dir + '_facet_effects.html', encoding='utf-8').read()
    assert effects.count('window.antSkipped.add(body && body.skipped_unavailable)') == 2
    for name, hook in (('_module_view.html', 'window.antSkipped.add(d.skipped_unavailable)'),
                       ('geneset_study.html', 'window.antSkipped.add(data.skipped_unavailable)')):
        assert hook in open(templates_dir + name, encoding='utf-8').read()
    assert 'data-skip-slot' in open(templates_dir + '_module_view.html', encoding='utf-8').read()


@pytest.fixture
def client_default(monkeypatch):
    return _client(monkeypatch)


# -- stats and help -----------------------------------------------------------

def test_about_page_shows_the_unavailable_count_to_admins_only(monkeypatch):
    client = _client(monkeypatch, databases=_copied_databases())
    admin = client.get('/about', headers=ADMIN).text
    assert 'id="about-unavailable"' in admin and '<div class="lbl">unavailable</div>' in admin
    for headers in (USER, {}):
        assert 'id="about-unavailable"' not in client.get('/about', headers=headers).text
    own = _client(monkeypatch).get('/about', headers=ADMIN).text
    assert 'id="about-unavailable"' not in own


def test_help_topic_explains_left_out_notes(monkeypatch):
    html = _client(monkeypatch).get('/help').text
    assert 'left out because their data cannot be read right now' in html
