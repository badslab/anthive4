"""The dataset status in the web UI (doc/DESIGN_dataset_status.md): the status line on the dataset page
(Private/Public badge, agreement, owner, "not set" for missing parts), the mix on the collection page
(status line, Status / Agreement / Owner columns with row filters), the Status / Agreement / Owner
filter chips of the collection list, and "private" instead of the stored "internal" in visible text.
ant-serve is faked in process, as in tests/test_web_browser.py."""
from __future__ import annotations

import copy
import re

import pytest

from tests.test_web_browser import _DATABASES, _INFO, _all_facets_visible, _fake_api_get, browser  # noqa: F401

# The status fields the API adds (GET /databases and /databases/{id}/info). GroupA/ds1 keeps the old payload
# (no status fields) to show the fallback; GroupA/ds2 and GroupB/ds3 carry them.
_STATUS = {
    'GroupA/ds2': {'visibility': 'public', 'agreement': 'cellxgene', 'agreement_class': 'open',
                   'agreement_ref': None, 'owner': 'holstege'},
    'GroupB/ds3': {'visibility': 'private', 'agreement': 'synapse', 'agreement_class': 'restricted',
                   'agreement_ref': 'syn2580853', 'owner': 'de_strooper'},
}


def _status_databases():
    databases = copy.deepcopy(_DATABASES)
    for db in databases:
        db.update(_STATUS.get(db['id'], {}))
    return databases


def _status_info():
    info = copy.deepcopy(_INFO)
    info['GroupB/ds3'] = {
        'file_id': 'ds3', 'title': 'Dataset Three', 'n_cells': 800, 'n_genes': 15000, 'collection': {},
        'organism': 'human', 'access': 'internal', 'obs': {'categorical': [], 'numerical': []},
        'layers': {'X': {}}, 'embeddings': {}, 'default_layer': 'X', 'top_genes': [], 'top_cat': [],
        'top_num': [], 'layer_stats': {}, 'markdown': None, **_STATUS['GroupB/ds3'],
    }
    return info


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    databases, info = _status_databases(), _status_info()

    def fake(api_url, path, **kwargs):
        if path == '/databases':
            return {'databases': databases}
        if path.startswith('/databases/') and path.endswith('/info'):
            db_id = path[len('/databases/'):-len('/info')]
            if db_id in info:
                return info[db_id]
        return _fake_api_get(api_url, path, **kwargs)

    monkeypatch.setattr(browser, '_api_get', fake)
    app = FastAPI()
    app.state.api_url = 'http://testapi'
    app.state.reports = []
    app.state.genesets_available = True
    app.include_router(browser.router)
    return TestClient(app)


def _block(html: str, element_id: str) -> str:
    start = html.index(f'id="{element_id}"')
    return html[start:html.index('</div>', start)]


# ── helpers ────────────────────────────────────────────────────────────────────

def test_owner_labels_are_readable_lab_names():
    assert browser.owner_label('de_strooper') == 'De Strooper'
    assert browser.owner_label('de_wit') == 'De Wit'
    assert browser.owner_label('switch') == 'Switch'
    assert browser.owner_label('van_der_berg') == 'Van Der Berg'
    assert browser.owner_label(None) == '' and browser.owner_label('  ') == ''


def test_agreement_labels_known_and_unknown():
    assert [browser.agreement_label(value) for value in ('open', 'cellxgene', 'synapse', 'vib', 'kuleuven', 'mta')] == [
        'open licence', 'CellxGene', 'Synapse DUA', 'VIB owned', 'KU Leuven', 'MTA']
    assert browser.agreement_label('SYNAPSE') == 'Synapse DUA'
    assert browser.agreement_label('ega_dac') == 'ega_dac'        # unknown values as they are
    assert browser.agreement_label(None) == ''


def test_visibility_comes_from_the_api_else_from_access():
    assert browser.dataset_visibility({'visibility': 'public', 'access': 'internal'}) == 'public'
    assert browser.dataset_visibility({'access': 'public'}) == 'public'
    assert browser.dataset_visibility({'access': 'internal'}) == 'private'
    assert browser.dataset_visibility({'access': 'restricted'}) == 'private'
    assert browser.dataset_visibility({}) == 'private'
    assert browser.dataset_visibility({'visibility': 'bogus', 'access': 'public'}) == 'public'


def test_agreement_class_falls_back_and_unknown_is_restricted():
    assert browser.dataset_status({'agreement': 'cellxgene'})['agreement_class'] == 'open'
    assert browser.dataset_status({'agreement': 'something_new'})['agreement_class'] == 'restricted'
    assert browser.dataset_status({'agreement': 'vib', 'agreement_class': 'open'})['agreement_class'] == 'open'
    assert browser.dataset_status({})['agreement_class'] == ''


def test_list_valued_status_fields_are_joined():
    """A sidecar list (two refs, two owners) reads as one line; blank items drop out."""
    status = browser.dataset_status({'agreement': 'synapse', 'agreement_ref': ['syn1', ' ', 'syn2'],
                                     'owner': ['voet', None]})
    assert status['agreement_ref'] == 'syn1, syn2' and status['owner'] == 'voet'
    assert browser.owner_label(['de_strooper', '']) == 'De Strooper'


def test_collection_status_counts_with_not_set_last():
    mix = browser.collection_status([{'access': 'internal', 'owner': 'holstege'}, {'access': 'public'},
                                     {'access': 'internal', 'owner': 'holstege', 'agreement': 'vib'}])
    assert mix['n'] == 3
    assert mix['visibility'] == [{'label': 'private', 'n': 2}, {'label': 'public', 'n': 1}]
    assert mix['owners'] == [{'label': 'Holstege', 'n': 2}, {'label': 'not set', 'n': 1}]
    assert mix['agreements'] == [{'label': 'VIB owned', 'n': 1}, {'label': 'not set', 'n': 2}]


def test_kuleuven_agreement_is_labelled_and_restricted():
    status = browser.dataset_status({'agreement': 'kuleuven'})     # no agreement_class from the API
    assert status['agreement_label'] == 'KU Leuven'
    assert status['agreement_class'] == 'restricted'
    assert status['agreement_tip'].startswith('KU Leuven owned data.')
    assert 'The terms are restricted' in status['agreement_tip']


# ── dataset page ───────────────────────────────────────────────────────────────

def test_dataset_page_shows_the_status_line(client):
    html = client.get('/browse/GroupB/ds3').text
    line = _block(html, 'ds-status')
    assert 'class="st-badge st-private" id="ds-visibility"' in line and '>Private</span>' in line
    assert '>Synapse DUA</span>' in line and '>syn2580853</span>' in line
    assert 'The terms are restricted' in line
    assert '>De Strooper</span>' in line
    assert 'not set' not in line
    assert 'data-glossary="dataset-status"' in line
    # the status line sits above the tab bar
    assert html.index('id="ds-status"') < html.index('id="ds-tab-bar"')


def test_dataset_page_without_status_fields_derives_visibility_and_says_not_set(client):
    line = _block(client.get('/browse/GroupA/ds1').text, 'ds-status')
    assert 'st-badge st-public' in line and '>Public</span>' in line
    assert line.count('<span class="st-unset">not set</span>') == 2


def test_dataset_page_icon_tooltip_says_private_not_internal(client):
    html = client.get('/browse/GroupB/ds3').text
    assert 'title="private · published"' in html
    assert 'internal · ' not in html


# ── collection page ────────────────────────────────────────────────────────────

def test_collection_page_shows_the_mix_and_status_columns(client):
    html = client.get('/browse/GroupA').text
    line = _block(html, 'coll-status')
    # one visibility for the whole collection: one badge, no count
    assert '>Public</span>' in line and 'st-private' not in line
    # two different owners and agreements, one of each missing: counts, number first, "not set" last
    owners = line[line.index('id="coll-owners"'):]
    assert re.search(r'>1</span> <span class="pv">Holstege</span> · <span title="1 of 2 datasets">1</span> '
                     r'<span class="st-unset">not set</span>', owners)
    assert '<span class="pk">agreements</span>' in line and '>CellxGene</span>' in line
    # varying owner and agreement get a filterable column; visibility does not vary here
    assert 'data-filter-field="owner">Owner' in html and 'data-filter-field="agreement">Agreement' in html
    assert 'data-filter-field="visibility"' not in html
    assert 'data-owner="Holstege"' in html and 'data-owner="not set"' in html
    assert 'data-agreement="CellxGene"' in html


def test_collection_page_with_one_owner_has_no_owner_column(client):
    html = client.get('/browse/GroupB').text
    line = _block(html, 'coll-status')
    assert '>Private</span>' in line and '<span class="pk">owner</span>' in line and '>De Strooper</span>' in line
    assert 'data-filter-field="owner"' not in html
    # the old access pill (lock + "internal") is gone; the status line says it
    assert 'internal</span>' not in html and '🔒' not in html


def test_collection_page_with_mixed_visibility_gets_a_status_column(client, monkeypatch):
    databases = _status_databases()
    for db in databases:
        if db['id'] == 'GroupA/ds2':
            db.update(visibility='private', access='internal')
    original = browser._api_get
    monkeypatch.setattr(browser, '_api_get', lambda api_url, path, **kw: (
        {'databases': databases} if path == '/databases' else original(api_url, path, **kw)))
    html = client.get('/browse/GroupA').text
    line = _block(html, 'coll-status')
    assert '>1 private</span>' in line and '>1 public</span>' in line
    assert 'data-filter-field="visibility">Status' in html and 'data-visibility="private"' in html


def test_source_pill_says_lab_generated_not_internal(client, monkeypatch):
    databases = [db for db in _status_databases() if db['id'] == 'GroupB/ds3']
    databases[0]['source'] = 'internal'
    monkeypatch.setattr(browser, '_api_get', lambda api_url, path, **kw: (
        {'databases': databases} if path == '/databases' else _fake_api_get(api_url, path, **kw)))
    html = client.get('/browse/GroupB').text
    assert 'lab-generated</span>' in html and '🧪 internal' not in html


# ── collection list ────────────────────────────────────────────────────────────

def test_collection_list_has_status_agreement_and_owner_filters(client):
    html = client.get('/collections').text
    for field, label in (('visibility', 'Status'), ('agreement', 'Agreement'), ('owner', 'Owner')):
        assert f'<div class="chip-group" data-field="{field}"><span class="chip-label">{label}</span></div>' in html
    assert "visibility: 'vis', agreement: 'agreement', owner: 'owner'" in html
    collections = {c['group_id']: c for c in browser.get_collection_list('http://testapi')}
    assert collections['GroupA']['facets']['visibility'] == ['public']
    assert collections['GroupA']['facets']['owner'] == ['Holstege', 'not set']
    assert collections['GroupA']['facets']['agreement'] == ['CellxGene', 'not set']
    assert collections['GroupB']['facets']['owner'] == ['De Strooper']
    assert collections['GroupB']['facets']['visibility'] == ['private']
    # status words are searchable
    assert 'de strooper' in collections['GroupB']['search_text'] and 'synapse dua' in collections['GroupB']['search_text']


def test_collection_list_shows_owner_and_agreement_and_says_private(client):
    html = client.get('/collections').text
    item = html[html.index('data-gid="GroupB"'):]
    item = item[:item.index('</li>')]
    assert '<span class="cat-owner"' in item and '>De Strooper</span>' in item
    assert '<span class="cat-agreement"' in item and '>Synapse DUA</span>' in item
    first = html[html.index('data-gid="GroupA"'):]
    assert 'not set' not in first[:first.index('</li>')]      # the list leaves missing parts out
    assert '>internal<' not in html and 'Not public (internal)' not in html


def test_landing_mark_reads_private(client):
    colls = [{'visibility_values': ['public']} for _ in range(2)] + [{'access_values': ['internal']}]
    assert browser.landing_access_marks(colls) == 'public'
    assert colls[2]['access_mark']['text'] == 'private'
    assert 'internal' not in colls[2]['access_mark']['title']


def test_old_landing_links_with_status_filters_go_to_the_collection_list(client):
    resp = client.get('/?owner=De%20Strooper', follow_redirects=False)
    assert resp.status_code == 302 and resp.headers['location'].startswith('/collections')


# ── wording ────────────────────────────────────────────────────────────────────

def test_help_page_has_the_status_section_closed_with_a_toc_link(client):
    html = client.get('/help').text
    assert '<details class="help-section" id="dataset-status"><summary>' in html
    assert '<a href="#dataset-status">' in html
    assert 'id="glossary-dataset-status"' in html


def test_status_text_follows_the_writing_rules():
    import help_content
    texts = [help_content.topic_html('dataset-status', ''), help_content.glossary_html('')]
    texts += [str(value) for value in browser._AGREEMENT_TIPS.values()]
    texts += [str(value) for value in browser._VISIBILITY_TIPS.values()]
    texts += [str(value) for value in browser.dataset_status({'agreement': 'mta', 'agreement_ref': 'X'}).values()]
    for text in texts:
        assert '—' not in text and 'honest' not in text.lower()
