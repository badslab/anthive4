"""The dataset status in the web UI (doc/DESIGN_dataset_status.md): the access tier badge (Public, Internal,
Private) and the PI chip on the dataset page, the collection page (every tier and PI of a mix), the collection
list (rows and the Access / Agreement / PI filter chips, old ``vis=`` links), search results, the browse lists
and the dataset rows of the gene and gene set views; "not set" for a missing agreement and "PI: unknown" for a
missing owner. ant-serve is faked in process, as in tests/test_web_browser.py."""
from __future__ import annotations

import copy
import json
import re

import markupsafe
import pytest

from tests.test_web_browser import _DATABASES, _INFO, _all_facets_visible, _fake_api_get, browser  # noqa: F401

# The status fields the API adds (GET /databases and /databases/{id}/info). GroupA/ds1 keeps the old payload
# (no status fields) to show the fallback; GroupA/ds2 and GroupB/ds3 carry them.
_STATUS = {
    'GroupA/ds2': {'visibility': 'public', 'access_tier': 'public', 'agreement': 'cellxgene',
                   'agreement_class': 'open', 'agreement_ref': None, 'owner': 'holstege'},
    'GroupB/ds3': {'visibility': 'private', 'access_tier': 'private', 'agreement': 'synapse',
                   'agreement_class': 'restricted', 'agreement_ref': 'syn2580853', 'owner': 'de_strooper'},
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


def _make_client(monkeypatch, databases, info):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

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


@pytest.fixture
def client(monkeypatch):
    return _make_client(monkeypatch, _status_databases(), _status_info())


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


def test_tier_comes_from_the_api_and_never_guesses_internal():
    assert browser.dataset_tier({'access_tier': 'internal', 'access': 'internal'}) == 'internal'
    assert browser.dataset_tier({'access_tier': 'Private'}) == 'private'
    # an older API without access_tier: public stays Public, everything else reads Private (the careful tier)
    assert browser.dataset_tier({'access': 'public'}) == 'public'
    assert browser.dataset_tier({'access': 'internal', 'agreement': 'vib'}) == 'private'
    assert browser.dataset_tier({'access_tier': 'bogus', 'visibility': 'public'}) == 'public'
    assert browser.dataset_tier({}) == 'private'
    status = browser.dataset_status({'access_tier': 'internal', 'owner': 'switch'})
    assert (status['tier'], status['tier_label'], status['owner_label']) == ('internal', 'Internal', 'Switch')
    assert status['tier_tip'].startswith("Internal. The lab's own")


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
    # tiers in the fixed order Public, Internal, Private; a missing PI is '' (rendered "PI: unknown")
    assert [(item['tier'], item['n']) for item in mix['tiers']] == [('public', 1), ('private', 2)]
    assert mix['pis'] == [{'label': 'Holstege', 'n': 2}, {'label': '', 'n': 1}]
    mixed = browser.collection_status([{'access_tier': 'private'}, {'access_tier': 'internal'},
                                       {'access_tier': 'public'}, {'access_tier': 'internal'}])
    assert [(item['label'], item['n']) for item in mixed['tiers']] == [('Public', 1), ('Internal', 2), ('Private', 1)]


def test_kuleuven_agreement_is_labelled_and_restricted():
    status = browser.dataset_status({'agreement': 'kuleuven'})     # no agreement_class from the API
    assert status['agreement_label'] == 'KU Leuven'
    assert status['agreement_class'] == 'restricted'
    assert status['agreement_tip'].startswith('KU Leuven owned data.')
    assert 'The terms are restricted' in status['agreement_tip']


# ── the badge component ────────────────────────────────────────────────────────

def _render(source: str, **context) -> str:
    return browser.templates.env.from_string('{% from "_macros.html" import tier_badge, pi_chip %}' + source).render(
        **context)


@pytest.mark.parametrize('tier, label, css', [('public', 'Public', 'tier-public'),
                                              ('internal', 'Internal', 'tier-internal'),
                                              ('private', 'Private', 'tier-private'),
                                              ('bogus', 'Private', 'tier-private')])
def test_tier_badge_macro_always_writes_the_label(tier, label, css):
    html = _render('{{ tier_badge(t) }}', t=tier)
    assert f'class="tier-badge {css}"' in html and f'>{label}</span>' in html
    assert 'data-help-topic="dataset-status"' in html and 'title="' in html
    assert str(markupsafe.escape(browser.TIER_TIPS[css.split('-')[1]])) in html
    counted = _render('{{ tier_badge(t, n=3, small=True) }}', t=tier)
    assert 'tier-sm' in counted and '<span class="tier-n">3</span> ' + label in counted and '3 datasets.' in counted


def test_pi_chip_macro_names_the_pi_and_warns_when_unknown():
    html = _render('{{ pi_chip("De Strooper") }}')
    assert 'class="pi-chip"' in html and '<span class="pi-k">PI:</span> De Strooper' in html
    assert 'data-glossary="pi"' in html
    unknown = _render('{{ pi_chip("") }}')
    assert 'class="pi-chip pi-unknown"' in unknown and '<span class="pi-k">PI:</span> unknown' in unknown
    assert browser.PI_UNKNOWN_TIP in unknown


def test_base_page_carries_the_js_twin_and_the_palette(client):
    html = client.get('/collections').text
    assert 'id="ant-tier"' in html and 'window.antTier' in html
    script = html[html.index('id="ant-tier"'):]
    script = script[:script.index('</script>')]
    assert '"internal": "Internal"' in script and 'data-help-topic="dataset-status"' in script
    for token in ('--tier-public-ink', '--tier-internal-ink', '--tier-private-ink', '--tier-pi-unknown-bg'):
        assert token in html
    # the tooltip bubble opens on the badges and links the help topic
    assert "SELECTOR = '.info, .fx-pill, .tier-badge, .pi-chip, .src-badge, .na-badge'" in html
    assert "'/help#' + topic" in html and 'What Public, Internal and Private mean' in html


# ── dataset page ───────────────────────────────────────────────────────────────

def test_dataset_page_shows_the_tier_badge_and_pi_first(client):
    html = client.get('/browse/GroupB/ds3').text
    line = _block(html, 'ds-status')
    assert 'class="tier-badge tier-private" id="ds-tier"' in line and '>Private</span>' in line
    assert 'id="ds-pi"' in line and '<span class="pi-k">PI:</span> De Strooper' in line
    assert line.index('id="ds-tier"') < line.index('id="ds-pi"') < line.index('id="ds-agreement"')
    # agreement and reference stay visible, secondary
    assert '>Synapse DUA</span>' in line and '>syn2580853</span>' in line
    assert 'The terms are restricted' in line
    assert 'not set' not in line and 'PI: unknown' not in line
    assert 'data-glossary="access-tier"' in line
    # the status line sits above the tab bar
    assert html.index('id="ds-status"') < html.index('id="ds-tab-bar"')


def test_dataset_page_internal_tier(client, monkeypatch):
    info = _status_info()
    info['GroupB/ds3'].update(access_tier='internal', agreement='vib', agreement_class='restricted', owner='switch')
    line = _block(_make_client(monkeypatch, _status_databases(), info).get('/browse/GroupB/ds3').text, 'ds-status')
    assert 'class="tier-badge tier-internal" id="ds-tier"' in line and '>Internal</span>' in line
    assert 'PI:</span> Switch' in line and '>VIB owned</span>' in line


def test_dataset_page_without_status_fields_falls_back_and_warns_on_the_pi(client):
    line = _block(client.get('/browse/GroupA/ds1').text, 'ds-status')
    assert 'tier-badge tier-public' in line and '>Public</span>' in line          # access public: Public
    assert 'class="pi-chip pi-unknown" id="ds-pi"' in line and 'PI:</span> unknown' in line
    assert line.count('<span class="st-unset">not set</span>') == 1               # the agreement


def test_dataset_page_icon_tooltip_does_not_contradict_the_tier(client):
    html = client.get('/browse/GroupB/ds3').text
    assert 'title="not public · published"' in html
    assert 'internal · ' not in html and 'title="private · ' not in html


# ── collection page ────────────────────────────────────────────────────────────

def test_collection_page_shows_one_tier_and_each_pi(client):
    html = client.get('/browse/GroupA').text
    line = _block(html, 'coll-status')
    tiers = line[line.index('id="coll-tiers"'):line.index('id="coll-pis"')]
    assert tiers.count('class="tier-badge') == 1 and '>Public</span>' in tiers and 'tier-n' not in tiers
    pis = line[line.index('id="coll-pis"'):line.index('id="coll-agreements"')]
    # two PIs (one missing): each chip with its count, the missing one as the warning chip
    assert 'PI:</span> Holstege <span class="pi-n">(1)</span>' in pis
    assert 'pi-chip pi-unknown' in pis and 'PI:</span> unknown <span class="pi-n">(1)</span>' in pis
    assert '<span class="pk">agreements</span>' in line and '>CellxGene</span>' in line
    # varying PI and agreement get a filterable column; the tier does not vary here
    assert 'data-filter-field="owner">PI' in html and 'data-filter-field="agreement">Agreement' in html
    assert 'data-filter-field="tier"' not in html
    assert 'data-owner="Holstege"' in html and 'data-owner="not set"' in html
    assert '<td data-label="PI"><span class="pi-chip pi-unknown pi-sm"' in html
    assert 'data-agreement="CellxGene"' in html


def test_collection_page_with_one_pi_has_no_pi_column(client):
    html = client.get('/browse/GroupB').text
    line = _block(html, 'coll-status')
    assert '>Private</span>' in line and 'PI:</span> De Strooper' in line and 'pi-n' not in line
    assert 'data-filter-field="owner"' not in html
    # the old access pill (lock + "internal") is gone; the status line says it
    assert 'internal</span>' not in html and '🔒' not in html


def test_collection_page_with_mixed_tiers_shows_each_tier_and_an_access_column(client, monkeypatch):
    databases = _status_databases()
    for db in databases:
        if db['id'] == 'GroupA/ds2':
            db.update(visibility='private', access='internal', access_tier='internal', agreement='vib')
    html = _make_client(monkeypatch, databases, _status_info()).get('/browse/GroupA').text
    line = _block(html, 'coll-status')
    tiers = line[line.index('id="coll-tiers"'):line.index('id="coll-pis"')]
    assert '<span class="tier-n">1</span> Public</span>' in tiers and '<span class="tier-n">1</span> Internal</span>' in tiers
    assert tiers.index('Public') < tiers.index('Internal')
    assert 'data-filter-field="tier">Access' in html and 'data-tier="Internal"' in html
    assert '<td data-label="Access"><span class="tier-badge tier-internal tier-sm"' in html


def test_source_pill_says_lab_generated_not_internal(client, monkeypatch):
    databases = [db for db in _status_databases() if db['id'] == 'GroupB/ds3']
    databases[0]['source'] = 'internal'
    monkeypatch.setattr(browser, '_api_get', lambda api_url, path, **kw: (
        {'databases': databases} if path == '/databases' else _fake_api_get(api_url, path, **kw)))
    html = client.get('/browse/GroupB').text
    assert 'lab-generated</span>' in html and '🧪 internal' not in html


# ── collection list ────────────────────────────────────────────────────────────

def test_collection_list_has_access_agreement_and_pi_filters(client):
    html = client.get('/collections').text
    for field, label in (('tier', 'Access'), ('agreement', 'Agreement'), ('owner', 'PI')):
        assert f'<div class="chip-group" data-field="{field}"><span class="chip-label">{label}</span></div>' in html
    assert 'data-field="visibility"' not in html
    assert "tier: 'tier', agreement: 'agreement', owner: 'owner'" in html
    collections = {c['group_id']: c for c in browser.get_collection_list('http://testapi')}
    assert collections['GroupA']['facets']['tier'] == ['public']
    assert collections['GroupB']['facets']['tier'] == ['private']
    assert collections['GroupA']['facets']['owner'] == ['Holstege', 'not set']
    assert collections['GroupA']['facets']['agreement'] == ['CellxGene', 'not set']
    assert collections['GroupB']['facets']['owner'] == ['De Strooper']
    # status words are searchable
    text = collections['GroupB']['search_text']
    assert 'de strooper' in text and 'synapse dua' in text and 'private' in text


def test_collection_list_hides_the_tier_filter_when_only_one_tier_is_visible(client, monkeypatch):
    # what a visitor without a login gets: public datasets only
    public_only = [db for db in _status_databases() if db['id'] != 'GroupB/ds3']
    # (?all=1: with one visible collection the list would jump straight into it)
    html = _make_client(monkeypatch, public_only, _status_info()).get('/collections?all=1').text
    assert '<div class="chip-group" data-field="tier">' not in html
    assert '<div class="chip-group" data-field="owner">' in html
    # a remembered tier choice is dropped when the chips are not there
    assert "!chipsEl.querySelector('.chip-group[data-field=\"tier\"]')" in html


def test_old_vis_links_map_to_tiers(client):
    html = client.get('/collections').text
    assert "var OLD_VIS = { public: ['public'], private: ['internal', 'private'] };" in html
    assert "params.has('vis')" in html
    resp = client.get('/?vis=private', follow_redirects=False)
    assert resp.status_code == 302 and resp.headers['location'].startswith('/collections')
    resp = client.get('/?tier=internal', follow_redirects=False)
    assert resp.status_code == 302 and resp.headers['location'].startswith('/collections?tier=internal')


def test_collection_list_rows_carry_tier_badges_and_pi_chips(client):
    html = client.get('/collections').text
    item = html[html.index('data-gid="GroupB"'):]
    item = item[:item.index('</li>')]
    status = item[item.index('class="cat-status'):]
    assert 'tier-badge tier-private tier-sm' in status and '>Private</span>' in status
    assert 'PI:</span> De Strooper' in status
    assert '<span class="cat-agreement"' in item and '>Synapse DUA</span>' in item
    first = html[html.index('data-gid="GroupA"'):]
    first = first[:first.index('</li>')]
    assert 'not set' not in first                                  # the list leaves a missing agreement out
    assert 'PI:</span> Holstege' in first and 'PI:</span> unknown' in first
    assert '>internal<' not in html and 'Not public (internal)' not in html and 'class="cat-lock"' not in html


def test_landing_mark_reads_private(client):
    colls = [{'visibility_values': ['public']} for _ in range(2)] + [{'access_values': ['internal']}]
    assert browser.landing_access_marks(colls) == 'public'
    assert colls[2]['access_mark']['text'] == 'private'
    assert 'internal' not in colls[2]['access_mark']['title']


def test_old_landing_links_with_status_filters_go_to_the_collection_list(client):
    resp = client.get('/?owner=De%20Strooper', follow_redirects=False)
    assert resp.status_code == 302 and resp.headers['location'].startswith('/collections')


def test_old_vis_links_select_the_tiers_in_a_real_browser(client):
    """vis=private (before 2.54.0) selects Internal and Private, vis=public selects Public."""
    sync_api = pytest.importorskip('playwright.sync_api')
    pages = {}
    for query in ('vis=private', 'vis=public', 'tier=internal'):
        pages[query] = client.get('/collections?' + query).text

    with sync_api.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch()
        except Exception as exc:  # browser binary not installed
            pytest.skip(f'chromium not available: {exc}')
        try:
            results = {}
            for query, html in pages.items():
                page = chromium.new_page()
                errors = []
                page.on('pageerror', lambda exc, errors=errors: errors.append(str(exc)))
                def serve(route, _request=None, html=html):
                    if route.request.url.startswith('http://anthive.test/collections'):
                        route.fulfill(status=200, content_type='text/html', body=html)
                    else:
                        route.fulfill(status=404, body='')
                page.route('**/*', serve)
                page.goto('http://anthive.test/collections?' + query)
                results[query] = {
                    'url': page.evaluate('location.search'),
                    'on': page.eval_on_selector_all('.chip-group[data-field="tier"] .chip.on', 'els => els.map(e => e.dataset.tier)'),
                    'shown': page.eval_on_selector_all('#cat-list .cat-item:not([hidden])', 'els => els.map(e => e.dataset.gid)'),
                    'errors': errors,
                }
                page.close()
        finally:
            chromium.close()
    assert results['vis=private']['url'] == '?tier=internal%7Cprivate'
    assert results['vis=private']['on'] == ['private'] and results['vis=private']['shown'] == ['GroupB']
    assert results['vis=public']['url'] == '?tier=public' and results['vis=public']['shown'] == ['GroupA']
    assert results['tier=internal']['shown'] == []
    assert all(not item['errors'] for item in results.values()), results


# ── search, browse lists and the gene / gene set views ─────────────────────────

def test_search_rows_carry_the_tier_and_pi():
    result = {'datasets': [{'db_id': 'B/x', 'group_id': 'B', 'file_id': 'x', 'title': 'X', 'access_tier': 'internal',
                            'owner': 'de_wit'},
                           {'db_id': 'B/y', 'group_id': 'B', 'file_id': 'y', 'title': 'Y'}],
              'collections': [{'group_id': 'B', 'title': 'B', 'access_tiers': ['private', 'public'],
                               'owners': ['holstege', 'switch']}]}
    datasets = browser._search_rows('datasets', result)
    assert (datasets[0]['tiers'], datasets[0]['pis']) == (['internal'], ['De Wit'])
    assert (datasets[1]['tiers'], datasets[1]['pis']) == ([], [])          # older API: no guessed badge
    collections = browser._search_rows('collections', result)
    assert collections[0]['tiers'] == ['public', 'private'] and collections[0]['pis'] == ['Holstege', 'Switch']


def test_search_page_renders_the_badges(client, monkeypatch):
    result = {'words': ['microglia'], 'n_datasets': 1, 'n_collections': 0,
              'datasets': [{'db_id': 'GroupB/ds3', 'group_id': 'GroupB', 'file_id': 'ds3', 'title': 'Dataset Three',
                            'collection': 'GroupB', 'access_tier': 'private', 'owner': None}]}
    original = browser._api_get
    monkeypatch.setattr(browser, '_api_get', lambda api_url, path, **kw: (
        result if path.startswith('/search') else original(api_url, path, **kw)))
    html = client.get('/search?q=microglia').text
    row = html[html.index('id="search-datasets"'):]
    assert 'class="fd-status tier-row"' in row and 'tier-badge tier-private tier-sm' in row
    assert 'pi-chip pi-unknown pi-sm' in row


def test_browse_rows_render_the_badges():
    from tests.test_web_browser import browser as web
    macro = web.templates.env.get_template('_front_door.html').module.fd_dataset_row
    html = str(macro({'href': '/browse/A/x', 'title': 'X', 'collection': 'A', 'access_tier': 'internal',
                      'owner': 'de_strooper'}))
    assert 'tier-badge tier-internal tier-sm' in html and 'PI:</span> De Strooper' in html
    assert 'tier-badge' not in str(macro({'href': '/browse/A/x', 'title': 'X', 'collection': 'A'}))


def test_catalog_search_rows_carry_the_status():
    import catalog_search
    row = catalog_search.dataset_row({'id': 'A/x', 'access_tier': 'internal', 'owner': 'switch'})
    assert (row['access_tier'], row['owner']) == ('internal', 'switch')
    hits, _total = catalog_search.search_collections(
        [{'id': 'A/x', 'collection': {'title': 'Alpha'}, 'access_tier': 'internal', 'owner': 'switch'},
         {'id': 'A/y', 'collection': {'title': 'Alpha'}, 'access_tier': 'public'}], ['alpha'], set())
    assert hits[0]['access_tiers'] == ['internal', 'public'] and hits[0]['owners'] == ['switch']


def test_view_dataset_rows_get_the_badge(client):
    databases = {db['id']: db for db in _status_databases()}
    view = {db_id: {'tier': browser.dataset_tier(db), 'pi': browser.owner_label(db.get('owner'))}
            for db_id, db in databases.items()}
    assert view['GroupB/ds3'] == {'tier': 'private', 'pi': 'De Strooper'}
    assert view['GroupA/ds1'] == {'tier': 'public', 'pi': ''}
    text = open(browser.__file__.replace('browser.py', 'templates/_views.html'), encoding='utf-8').read()
    ds_name = text[text.index('function dsName('):text.index('var cardsReady')]
    assert "window.antTier.badge(db.tier, { small: true })" in ds_name
    # the badge is outside the link, so a click on it opens its meaning instead of the dataset
    assert ds_name.index('</a>') < ds_name.index("+ tier + '</span>'")
    card = text[text.index('function cardHtml('):text.index('function dsName(')]
    assert 'window.antTier.pi(db.pi' in card and "'private'" not in card


def test_gene_page_badges_render_in_a_real_browser(client):
    """dsName with the tier badge, built from the page's dataset map, renders as text in a browser."""
    sync_api = pytest.importorskip('playwright.sync_api')
    html = client.get('/collections').text
    head = html[:html.index('</head>')] + '</head><body><div id="out"></div></body></html>'
    with sync_api.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch()
        except Exception as exc:  # browser binary not installed
            pytest.skip(f'chromium not available: {exc}')
        try:
            page = chromium.new_page()
            page.set_content(head)
            out = page.evaluate("""() => {
                document.getElementById('out').innerHTML = window.antTier.badge('internal') + window.antTier.pi('')
                  + window.antTier.badge('<img src=x onerror=alert(1)>') + window.antTier.pi('<b>x</b>');
                return {text: document.getElementById('out').innerText, imgs: document.querySelectorAll('#out img, #out b').length,
                        tiers: Array.from(document.querySelectorAll('.tier-badge')).map(e => e.dataset.tier)};
            }""")
        finally:
            chromium.close()
    assert out['imgs'] == 0 and out['tiers'] == ['internal', 'private']
    assert 'Internal' in out['text'] and 'PI: unknown' in out['text'] and 'PI: <b>x</b>' in out['text']


# ── wording ────────────────────────────────────────────────────────────────────

def test_help_page_has_the_status_section_closed_with_a_toc_link(client):
    html = client.get('/help').text
    assert '<details class="help-section" id="dataset-status"><summary>' in html
    assert '<a href="#dataset-status">Public, Internal, Private and the PI</a>' in html
    for slug in ('dataset-status', 'access-tier', 'tier-public', 'tier-internal', 'tier-private', 'pi'):
        assert f'id="glossary-{slug}"' in html, slug
    section = html[html.index('id="dataset-status"'):]
    section = section[:section.index('</details>')]
    assert 'id="dataset-status-agreement"' in section and 'PI: unknown' in section


def test_status_text_follows_the_writing_rules():
    import help_content
    texts = [help_content.topic_html('dataset-status', ''), help_content.topic_html('dataset-status-agreement', ''),
             help_content.glossary_html('')]
    texts += [str(value) for value in browser._AGREEMENT_TIPS.values()]
    texts += [str(value) for value in browser._VISIBILITY_TIPS.values()]
    texts += [str(value) for value in browser.TIER_TIPS.values()] + [browser.PI_TIP, browser.PI_UNKNOWN_TIP]
    texts += [str(value) for value in browser.dataset_status({'agreement': 'mta', 'agreement_ref': 'X'}).values()]
    for text in texts:
        assert '—' not in text and 'honest' not in text.lower()


def test_tier_tips_say_what_mark_decided():
    tips = browser.TIER_TIPS
    assert 'Open to anyone' in tips['public']
    assert "lab's own or openly licensed" in tips['internal'] and 'Fine to discuss inside the lab' in tips['internal']
    assert 'Synapse DUA' in tips['private'] and 'MTA' in tips['private'] and 'unknown' in tips['private']
    assert 'check the agreement' in tips['private']
    assert json.dumps(tips)                                  # serialisable for the JS twin
    assert not re.search(r'\b(Status|Owner): ', ' '.join(tips.values()))
