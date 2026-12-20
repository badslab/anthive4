"""Web UI of the multi-bucket design: "from <site>" and "unavailable" badges, the admin Data location block."""
import copy
import re

import pytest

from tests.test_web_browser import browser  # noqa: F401
from tests.test_web_dataset_status import _make_client, _status_databases, _status_info

ADMIN = {'Remote-User': 'mf', 'Remote-Groups': 'admins'}
USER = {'Remote-User': 'ann', 'Remote-Groups': 'users'}
LOCATION = {'bucket': 'bds1', 'mode': 'ro',
            'source_deviations': ['source_data_changed', 'source_terms_changed', 'source_annotation_differs']}


def _with_fields(fields_by_id):
    databases, info = _status_databases(), _status_info()
    for db in databases:
        db.update(copy.deepcopy(fields_by_id.get(db['id'], {})))
    for db_id, fields in fields_by_id.items():
        info[db_id] = {**copy.deepcopy(info[db_id]), **copy.deepcopy(fields)} if db_id in info else info.get(db_id)
    return databases, info


@pytest.fixture
def copied_client(monkeypatch):
    """GroupA/ds1 copied from intern; GroupA/ds2 copied and unavailable; GroupB/ds3 the site's own."""
    fields = {'GroupA/ds1': {'served_from': {'site': 'intern'}, 'data_location': LOCATION},
              'GroupA/ds2': {'served_from': {'site': 'intern'}, 'available': False,
                             'unavailable_reason': 'unreachable', 'data_location': {**LOCATION, 'source_deviations': []}}}
    databases, info = _with_fields(fields)
    return _make_client(monkeypatch, databases, info)


@pytest.fixture
def own_client(monkeypatch):
    return _make_client(monkeypatch, _status_databases(), _status_info())


# -- helpers ------------------------------------------------------------------

def test_copied_source_reads_the_contract_fields():
    assert browser.copied_source({})['site'] == '' and browser.copied_source({})['available'] is True
    source = browser.copied_source({'served_from': {'site': 'intern'}, 'available': False,
                                    'unavailable_reason': 'forbidden', 'data_location': LOCATION})
    assert source['site'] == 'intern' and 'held and maintained by site intern' in source['site_tip']
    assert source['available'] is False and 'not allowed' in source['unavailable_tip']
    assert [item['code'] for item in source['location']['deviations']] == LOCATION['source_deviations']
    assert source['location']['bucket'] == 'bds1' and source['location']['mode'] == 'ro'


def test_unknown_reason_and_malformed_fields_do_not_break():
    source = browser.copied_source({'served_from': 'intern', 'available': False, 'data_location': 'x'})
    assert source['site'] == '' and source['unavailable_tip'] == browser.UNAVAILABLE_FALLBACK
    assert source['location'] is None
    assert browser.copied_source({'available': True})['unavailable_tip'] == ''


def test_deviation_text_names_the_remedy_and_has_no_em_dash():
    for text in browser.DEVIATION_TEXT.values():
        assert '<code>ant share copy --update</code>' in text and '\u2014' not in text


# -- badges -------------------------------------------------------------------

def test_dataset_page_shows_from_badge_next_to_the_status_chips(copied_client):
    html = copied_client.get('/browse/GroupA/ds1', headers=USER).text
    assert 'id="ds-source"' in html and '>from intern<' in html
    assert 'held and maintained by site intern' in html and 'data-help-topic="copied-datasets"' in html
    assert 'id="ds-unavailable"' not in html


def test_dataset_page_of_an_own_dataset_has_no_badges(own_client):
    html = own_client.get('/browse/GroupA/ds1', headers=USER).text
    assert 'id="ds-source"' not in html and 'id="ds-unavailable' not in html and 'id="ds-location"' not in html


def test_collection_table_marks_copied_and_unavailable_rows(copied_client):
    html = copied_client.get('/browse/GroupA', headers=USER).text
    assert html.count('class="src-badge src-sm"') == 2 and html.count('class="na-badge na-sm"') == 1
    assert 'cannot be reached right now' in html


def test_collection_without_copies_has_no_badges(own_client):
    html = re.sub(r'<script.*?</script>', '', own_client.get('/browse/GroupB', headers=USER).text, flags=re.S)
    assert '<span class="src-badge' not in html and '<span class="na-badge' not in html


# -- unavailable --------------------------------------------------------------

def test_unavailable_dataset_shows_a_notice_and_no_data_controls(copied_client):
    html = copied_client.get('/browse/GroupA/ds2', headers=USER).text
    assert 'id="ds-unavailable-badge"' in html and 'id="ds-unavailable"' in html
    notice = html[html.index('id="ds-unavailable"'):]
    notice = notice[:notice.index('</div>')]
    assert 'not available right now' in notice and 'cannot be reached right now' in notice
    assert 'id="viz-menu"' not in html and 'id="ds-open-notebook"' not in html
    assert '#tab-genes, #tab-data' in html


def test_readable_dataset_keeps_its_viz_menu(copied_client):
    html = copied_client.get('/browse/GroupA/ds1', headers=USER).text
    assert 'id="viz-menu"' in html and '#tab-genes, #tab-data' not in html


# -- controls on copied datasets ---------------------------------------------

def test_no_data_changing_control_on_a_copied_dataset(copied_client):
    html = copied_client.get('/browse/GroupA/ds1', headers=USER).text.lower()
    for word in ('rescore', 'deposit-update', 'add obs column', 'obs_write', 'save annotation'):
        assert word not in html, word
    assert 'href="/admin/edit/' not in html


# -- admin block --------------------------------------------------------------

def test_admin_sees_the_data_location_block_closed_with_plain_warnings(copied_client):
    html = copied_client.get('/browse/GroupA/ds1', headers=ADMIN).text
    block = html[html.index('<details class="ds-location"'):]
    block = block[:block.index('</details>')]
    assert ' open' not in block.split('>')[0]
    assert 'bds1' in block and 'read-only' in block
    for code in LOCATION['source_deviations']:
        assert f'data-code="{code}"' in block
    assert '<code>ant share copy --update</code>' in block


def test_admin_block_says_when_the_copy_matches(copied_client):
    html = copied_client.get('/browse/GroupA/ds2', headers=ADMIN).text
    assert 'id="ds-location"' in html and 'matches the owning site' in html


def test_non_admin_never_sees_the_data_location_block(copied_client):
    html = copied_client.get('/browse/GroupA/ds1', headers=USER).text
    assert 'id="ds-location"' not in html and 'bds1' not in html
    assert 'id="ds-location"' not in copied_client.get('/browse/GroupA/ds1').text


# -- help ---------------------------------------------------------------------

def test_help_page_has_the_copied_datasets_topic_under_dataset_status(copied_client):
    html = copied_client.get('/help').text
    assert 'id="copied-datasets"' in html and 'from intern' in html
    assert 'cannot be annotated' in html or 'cannot annotate' in html


def test_description_and_overview_render_on_an_unavailable_dataset(monkeypatch):
    fields = {'GroupA/ds2': {'served_from': {'site': 'intern'}, 'available': False, 'unavailable_reason': 'missing',
                             'markdown': '## About\nOwner-written **description**.'}}
    databases, info = _with_fields(fields)
    html = _make_client(monkeypatch, databases, info).get('/browse/GroupA/ds2', headers=USER).text
    assert 'id="tab-overview"' in html and 'Owner-written' in html
    assert 'data-tab="overview"' in html and 'id="ds-unavailable"' in html
    assert 'when the dataset has them' in html
