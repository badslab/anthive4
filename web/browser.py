"""
Web browser routes for Anthive

Provides HTML interface for browsing single-cell datasets.
Data is sourced entirely from the ant-serve REST API.
"""

import base64
import difflib
import html as html_lib
import re
import sys
import threading
import time
import unicodedata
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote as url_quote, urlencode

import contextvars

import requests
from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pathlib import Path

# lib/ is one level up from web/
_lib_dir = Path(__file__).parent.parent / 'lib'
if str(_lib_dir) not in sys.path:
    sys.path.insert(0, str(_lib_dir))
from facet_aliases import canonical_facet  # noqa: E402
import help_content  # noqa: E402
import safe_markdown  # noqa: E402
import celltype_groups  # noqa: E402
import catalog_search  # noqa: E402
import dataset_access  # noqa: E402
import auth_rules  # noqa: E402
from de_labels import DE_TECHNICAL_TERM, de_method_level  # noqa: E402
from cell_level_scope import DONOR_COLUMNS  # noqa: E402

from canonical_columns import is_canonical_column, strip_ant_prefix  # noqa: E402

# Who the current page request is for, forwarded on every server-side API
# call (_api_get): Remote-User of a signed-in visitor, else
# X-Anthive-Anonymous, so ant-serve never mistakes a proxied anonymous visit
# for a local tool and hides access=internal datasets from it
# (lib/dataset_access.py). Empty outside a request (background probes).
_REQUEST_IDENTITY: contextvars.ContextVar = contextvars.ContextVar('anthive_web_identity', default=None)
# Per-request memo of GET /databases (GitLab #102): one page used to fetch the full list several
# times. A fresh dict per request (bound with the identity, so it never crosses visitors); None
# outside a request, where nothing is memoised.
_REQUEST_DATABASES: contextvars.ContextVar = contextvars.ContextVar('anthive_web_databases', default=None)


async def _bind_request_identity(request: Request) -> None:
    """Router dependency (async, so the value reaches the threadpool handlers)."""
    user = (request.headers.get('Remote-User') or '').strip()
    _REQUEST_IDENTITY.set({'Remote-User': user} if user else {'X-Anthive-Anonymous': '1'})
    _REQUEST_DATABASES.set({})


def _forwarded_identity() -> Dict[str, str]:
    return dict(_REQUEST_IDENTITY.get() or {})


def _with_request_identity(func):
    """``func`` for a worker thread: runs with the identity of the request that
    created it (a ThreadPoolExecutor thread does not inherit context vars)."""
    identity = _REQUEST_IDENTITY.get()
    databases_memo = _REQUEST_DATABASES.get()

    def run(*args, **kwargs):
        _REQUEST_IDENTITY.set(identity)
        _REQUEST_DATABASES.set(databases_memo)
        return func(*args, **kwargs)
    return run


router = APIRouter(dependencies=[Depends(_bind_request_identity)])
templates_dir = Path(__file__).parent / 'templates'
templates = Jinja2Templates(directory=str(templates_dir))
templates.env.filters['urlencode'] = url_quote


# ── Reviewed ("OK-ed") views ─────────────────────────────────────────────────
#
# One place that says which data views are approved. Every other view stays fully
# reachable but is greyed: a muted nav link or tab with a "preview" marker and a tooltip,
# plus a slim banner on the page itself. To approve a view, add its key to
# APPROVED_VIEWS. Utility pages (help, about, privacy, settings, account, api-guide,
# admin, library, papers) are not data views and are not part of this mechanism.
VIEW_REGISTRY: Dict[str, str] = {
    'datasets': 'Datasets: catalogue, collection and dataset pages',
    'genes': 'Genes: landing page',
    'genesets': 'Gene sets: landing, study and experiment pages',
    'gene-expression': 'Gene page, Expression tab',
    'geneset-expression': 'Gene set page, Expression tab',
    'facets': 'Facets: index and facet pages',
    'donor-groups': 'Donor groups',
    'genesets-variability': 'Gene set variability across datasets',
    'gene-detection': 'Gene page, Detection tab (the earlier expression table)',
    'gene-shifts': 'Gene page, Facet DE tab',
    'gene-variability': 'Gene page, Donor variability tab',
    'gene-author-de': 'Gene page, Other DE (author and custom) tab',
    'gene-atlas': 'Gene page, Atlas tab (old)',
    'geneset-score': 'Gene set page, Module score tab (the earlier expression table)',
    'geneset-shifts': 'Gene set page, Facet DE tab',
    'geneset-variability': 'Gene set page, Donor variability tab',
    'geneset-genes': 'Gene set page, Genes tab',
    'geneset-page': 'Gene set page, Gene set page (old) tab',
    'dataset-facet-gene': 'Dataset page, Facet > Gene sub-tab (facet x cell type matrix of gene results)',
    'dataset-other-de': 'Dataset page, Other DE (author and custom) under the Facet > Gene and GS matrices',
    'gene-other-de': 'Gene page, Other DE (author and custom) on the Facet DE tab',
    'older-views': 'The Older views menu of the gene, gene set and facet pages (earlier designs)',
    'dataset-facet-gs': 'Dataset page, Facet GS tab (gene set scores by annotation column, per cell)',
    'artefacts': 'Artefacts: the Artefacts tab of a dataset, the artefact list of a collection, the artefact page',
    'front-door': 'Front page: the logo, one search box, a browse line, example questions after a minute idle',
    'search': 'Search results: datasets, genes, gene sets and papers for the words typed',
    'browse-disease': 'Browse by disease: dataset counts per disease and the dataset list of one disease',
    'browse-celltype': 'Browse by cell type: dataset counts per cell type and the dataset list of one cell type',
    'journal': 'Dataset page, Journal tab: notes, reports, events and download counts of the dataset',
    'journal-open': 'Open reports: data errors, annotation concerns and data requests across the site',
    'user-admin': 'Users: the admin page for local Authelia accounts (add, groups, disable, new password)',
}
APPROVED_VIEWS = frozenset({
    'datasets', 'genes', 'genesets', 'gene-expression', 'geneset-expression',
    'front-door',   # approved by Mark 2026-10-27 (minimal version: logo, search box, delayed examples)
})
VIEW_PREVIEW_TIP = 'This view is still being reviewed; results may change.'


def view_approved(key: str) -> bool:
    """True when the view ``key`` is in ``APPROVED_VIEWS``.

    Args:
        key: a key of ``VIEW_REGISTRY``.

    Returns:
        Whether the view has been reviewed and approved.

    Raises:
        KeyError: for an unknown key, so a typo in a template fails loudly in the tests.
    """
    if key not in VIEW_REGISTRY:
        raise KeyError(f'unknown view key: {key}')
    return key in APPROVED_VIEWS


def view_class(key: str) -> str:
    """CSS class for a view's nav link or tab: ``vw-preview`` when it is not approved, else empty."""
    return '' if view_approved(key) else 'vw-preview'


def view_tip(key: str, text: str = '') -> str:
    """Tooltip for a nav link or tab: the preview notice (after ``text``) when not approved, else ``text``."""
    if view_approved(key):
        return text
    return (text + ' ' if text else '') + VIEW_PREVIEW_TIP


def _error_page(request: Request, message: str, status_code: int = 404, hint: Optional[str] = None,
                back: Optional[Tuple[str, str]] = None) -> HTMLResponse:
    """The one error page of the web UI (error.html): a breadcrumb, one sentence, an optional hint and a link back."""
    message = str(message).replace(' \u2014 ', ': ')
    return templates.TemplateResponse(request, "error.html", {
        "message": message, "status_code": status_code, "hint": hint,
        "back_href": back[0] if back else '/', "back_label": back[1] if back else 'back to the datasets',
    }, status_code=status_code)


def install_error_pages(app: Any) -> None:
    """Render HTTP errors of page routes with error.html (JSON stays JSON for /api paths and JSON clients)."""
    from starlette.exceptions import HTTPException as StarletteHTTPException
    from fastapi.responses import JSONResponse

    @app.exception_handler(StarletteHTTPException)
    async def _page_error(request: Request, exc: StarletteHTTPException):  # noqa: ANN202
        wants_html = 'text/html' in (request.headers.get('accept') or '') and not request.url.path.startswith('/api')
        if not wants_html:
            return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
        message = 'This page does not exist.' if exc.status_code == 404 else str(exc.detail)
        return _error_page(request, message, exc.status_code)


# Display labels for controlled vocabulary values (S9): raw tokens stay in tooltips and the id strip.
_VALUE_LABELS = {
    '10x_chromium': '10x Chromium', '10x_chromium_3p_v2': '10x Chromium 3p v2', '10x_chromium_3p_v3': '10x Chromium 3p v3',
    '10x_chromium_5p': '10x Chromium 5p', '10x_flex': '10x Flex', '10x_multiome': '10x Multiome', '10x_visium': '10x Visium', '10x_xenium': '10x Xenium',
    '10x_scrna': '10x single cell', '10x_snrna': '10x single nucleus', 'smart-seq2': 'Smart-seq2', 'smart_seq2': 'Smart-seq2',
    'post_mortem_tissue': 'post-mortem tissue', 'in_vitro_2d': 'in vitro (2D)', 'in_vitro_3d': 'in vitro (3D)',
    'bulk_tissue': 'bulk tissue', 'human_postmortem': 'human post-mortem', 'xenograft_human_in_mouse': 'xenograft (human in mouse)',
}


def display_value(value: Any) -> str:
    """A readable label for a controlled vocabulary value ('10x_chromium' -> '10x Chromium'); lists are joined."""
    if isinstance(value, (list, tuple)):
        return ', '.join(display_value(item) for item in value)
    text = str(value if value is not None else '').strip()
    return _VALUE_LABELS.get(text.lower(), text.replace('_', ' '))


templates.env.filters['display_value'] = display_value
# names from the data stores may carry em-dashes; the UI shows a colon instead (UI rule 2)
templates.env.filters['no_dash'] = lambda text: str(text if text is not None else '').replace(' \u2014 ', ': ').replace('\u2014', ', ')
templates.env.globals['view_approved'] = view_approved
# MA plots need a mean expression, which only the pseudobulk-style DE methods store
templates.env.globals['de_has_mean'] = lambda method: de_method_level(method).startswith('donor')
templates.env.globals['view_class'] = view_class
templates.env.globals['view_tip'] = view_tip
templates.env.globals['VIEW_PREVIEW_TIP'] = VIEW_PREVIEW_TIP


_DEFAULT_ISSUE_TRACKER_URL = 'https://gitlab.kuleuven.be/bdslab/anthive/anthive4/-/issues'
_issue_tracker_cfg: list = []      # [value] once read from anthive.yaml


def _issue_tracker_url() -> str:
    """User-menu "Report an issue" target ('' hides the entry). The env var
    wins and is read per render; the config value is read once."""
    import os  # noqa: PLC0415
    if 'ANTHIVE_ISSUE_TRACKER_URL' in os.environ:
        return os.environ['ANTHIVE_ISSUE_TRACKER_URL'].strip()
    if not _issue_tracker_cfg:
        try:
            from config import get_issue_tracker_url, load_config  # noqa: PLC0415
            _issue_tracker_cfg.append(get_issue_tracker_url(load_config()))
        except Exception:  # config unavailable (tests import this module bare)
            _issue_tracker_cfg.append(_DEFAULT_ISSUE_TRACKER_URL)
    return _issue_tracker_cfg[0]


templates.env.globals['issue_tracker_url'] = _issue_tracker_url

_DEFAULT_DOCS_BASE_URL = 'https://gitlab.kuleuven.be/bdslab/anthive/anthive4/-/blob/main/doc'
_docs_base_cfg: list = []          # [value] once read from anthive.yaml


def _docs_base_url() -> str:
    """Folder of the detailed docs the help pages link to (no trailing /)."""
    if not _docs_base_cfg:
        try:
            from config import get_docs_base_url, load_config  # noqa: PLC0415
            _docs_base_cfg.append(get_docs_base_url(load_config()))
        except Exception:  # config unavailable (tests import this module bare)
            _docs_base_cfg.append(_DEFAULT_DOCS_BASE_URL)
    return _docs_base_cfg[0]


templates.env.globals['docs_base_url'] = _docs_base_url


# ── ui switches (site.yaml ui:, anthive.yaml ui:) ───────────────────────────────
#
# A public mirror can switch off parts of the UI: facets, caveats, api, mcp, jupyter
# (config.get_ui_settings). A part that is off disappears from every page and
# its own pages answer 404 (`_require_ui`). Read once; tests set `_ui_cfg`.

_UI_PARTS = ('facets', 'caveats', 'api', 'mcp', 'jupyter')
_ui_cfg: Dict[str, bool] = {}


def _ui() -> Dict[str, bool]:
    """The ui switches of this site, every part on unless the config says otherwise."""
    if not _ui_cfg:
        try:
            from config import get_ui_settings, load_config  # noqa: PLC0415
            _ui_cfg.update(get_ui_settings(load_config()))
        except Exception as error:  # config unavailable (tests import this module bare) or invalid
            print(f"ui settings unavailable, every part stays on: {error}")
            _ui_cfg.update({part: True for part in _UI_PARTS})
    return {part: bool(_ui_cfg.get(part, True)) for part in _UI_PARTS}


class _UiFlags:
    """Jinja global ``ui``: ``{% if ui.facets %}``, read per render."""

    def __getattr__(self, name: str) -> bool:
        if name not in _UI_PARTS:
            raise AttributeError(name)
        return _ui()[name]


templates.env.globals['ui'] = _UiFlags()

_caveats_mode_cfg: List[str] = []


def _caveats_mode() -> str:
    """``ui.caveats`` as all, serious or off (read once; tests set ``_caveats_mode_cfg``)."""
    if not _caveats_mode_cfg:
        try:
            from config import get_caveats_mode, load_config  # noqa: PLC0415
            _caveats_mode_cfg.append(get_caveats_mode(load_config()))
        except Exception:  # noqa: BLE001 - config unavailable: follow the ui switch
            _caveats_mode_cfg.append('all')
    if not _ui()['caveats']:
        return 'off'
    return _caveats_mode_cfg[0]


def _shown_caveats(caveats: Any) -> List[Dict[str, Any]]:
    """The caveats a page shows: all, only the serious ones (``ui.caveats: serious``: level high and known
    defects), or none (``ui.caveats: false``)."""
    from metadata import caveats_for_mode  # noqa: PLC0415
    return caveats_for_mode(caveats, _caveats_mode())


def _require_ui(part: str):
    """Route dependency: 404 when ``part`` is switched off on this site."""
    def check() -> None:
        if not _ui()[part]:
            from fastapi import HTTPException  # noqa: PLC0415
            raise HTTPException(status_code=404, detail='not found')
    return check


def _ui_hidden() -> List[str]:
    """Parts of the UI switched off on this site (help leaves them out)."""
    return [part for part, shown in _ui().items() if not shown]


def _help_topic_html(topic_id: str) -> Markup:
    """Body of a help topic (and its child subsections) for the help page,
    without the topics and passages of parts switched off on this site."""
    return Markup(help_content.topic_html(topic_id, _docs_base_url(), hidden=_ui_hidden()))


def _help_glossary_html() -> Markup:
    """The glossary entries of ``lib/help_content`` as ``<dt>/<dd>`` pairs
    (terms of parts switched off on this site left out)."""
    return Markup(help_content.glossary_html(_docs_base_url(), hidden=_ui_hidden()))


templates.env.globals['help_topic_html'] = _help_topic_html
templates.env.globals['help_glossary_html'] = _help_glossary_html


# ── Stack version for the top-bar badge ──────────────────────────────────────
#
# The badge shows the running API's version (GET /health). It is fetched in a
# background thread and cached, so a page render never waits on the API.

def _read_web_version() -> str:
    try:
        text = (_lib_dir / '__init__.py').read_text()
        match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.M)
        return match.group(1) if match else ''
    except OSError:
        return ''


_WEB_VERSION = _read_web_version()
_VERSION_TTL_OK = 120.0
_VERSION_TTL_FAIL = 15.0
_version_state: Dict[str, Any] = {'api': None, 'ok': False, 'checked': 0.0, 'refreshing': False}
_version_lock = threading.Lock()


def _refresh_api_version(api_url: str) -> None:
    api_version, ok = None, False
    try:
        response = requests.get(f"{api_url.rstrip('/')}/health", timeout=3)
        response.raise_for_status()
        api_version = (response.json() or {}).get('api_version') or None
        ok = bool(api_version)
    except Exception:
        pass
    with _version_lock:
        _version_state.update(api=api_version if ok else _version_state['api'], ok=ok,
                              checked=time.monotonic(), refreshing=False)


def _stack_version(request: Request) -> Dict[str, str]:
    """Version badge data: shown text, tooltip and whether the API answered."""
    now = time.monotonic()
    with _version_lock:
        ttl = _VERSION_TTL_OK if _version_state['ok'] else _VERSION_TTL_FAIL
        stale = now - _version_state['checked'] > ttl
        start = stale and not _version_state['refreshing']
        if start:
            _version_state['refreshing'] = True
        api_version, ok, checked = _version_state['api'], _version_state['ok'], _version_state['checked']
    if start:
        try:
            api_url = request.app.state.api_url
            threading.Thread(target=_refresh_api_version, args=(api_url,), daemon=True).start()
        except Exception:
            with _version_lock:
                _version_state['refreshing'] = False
    web = _WEB_VERSION or 'unknown'
    if ok and api_version:
        title = f"Anthive version {api_version} (API)"
        title += f", web {web}" if web != api_version else ", web the same"
        return {'shown': api_version, 'title': title + ". Click for the changelog.", 'ok': 'yes'}
    reason = 'API unreachable' if checked else 'API version not checked yet'
    return {'shown': web, 'title': f"Anthive web {web} ({reason}). Click for the changelog.", 'ok': ''}


templates.env.globals['stack_version'] = _stack_version


def _obs_col_info(name: str) -> dict:
    """Return display metadata for an obs column name.

    Used as a Jinja global so templates can decide how to render a column
    label without importing Python logic.

    Args:
        name: The raw obs column name (e.g. ``'ant_braak'`` or ``'cell_type'``).

    Returns:
        A dict with keys:
        - ``is_canonical`` (bool): True when the name matches the ``ant_<tag>`` pattern.
        - ``tag`` (str | None): The bare tag without prefix (``'braak'``), or None.
        - ``display_name`` (str): Label to show — stripped prefix for canonical cols,
          unchanged otherwise.
    """
    canonical = is_canonical_column(name)
    return {
        'is_canonical': canonical,
        'tag': strip_ant_prefix(name) if canonical else None,
        'display_name': strip_ant_prefix(name) if canonical else name,
    }


templates.env.globals['obs_col_info'] = _obs_col_info

# The large anthive logo (ant in a teal ring with hexagonal cells, 512 px RGBA),
# base64-inlined once at import so the About page and the front door stay
# self-contained, no static/ dir or asset route (see web/CLAUDE.md).
try:
    _LOGO_DATA_URI = 'data:image/png;base64,' + base64.b64encode(
        (Path(__file__).parent / 'anthive_logo.png').read_bytes()
    ).decode('ascii')
except Exception:  # asset missing — page still renders, just without the mark
    _LOGO_DATA_URI = ''
templates.env.globals['brand_logo'] = _LOGO_DATA_URI


def _svg_data_uri(svg_text: str) -> str:
    return 'data:image/svg+xml;base64,' + base64.b64encode(svg_text.encode('utf-8')).decode('ascii')


# The animated logo of the front door only (an ant marching over hex cells, CSS animations inside the SVG,
# no script). Shown as an <img> data URI like the PNG above: an SVG loaded as an image runs its own CSS
# animations, never scripts, and its <style> is not page style, so the page needs no style-src change.
# The still copy (every animation off) is what a visitor with prefers-reduced-motion gets, through a
# <picture> source in front_door.html; the SVG also carries the same media rule itself.
try:
    _animated_logo_svg = (Path(__file__).parent / 'anthive_logo_animated.svg').read_text(encoding='utf-8')
    _ANIMATED_LOGO_DATA_URI = _svg_data_uri(_animated_logo_svg)
    _ANIMATED_LOGO_STILL_DATA_URI = _svg_data_uri(
        _animated_logo_svg.replace('</style>', '* { animation: none !important; }\n</style>', 1))
except Exception:  # asset missing: the front door falls back to the PNG logo
    _ANIMATED_LOGO_DATA_URI = _ANIMATED_LOGO_STILL_DATA_URI = ''

# Small round icon for the topbar (every page), 56 px for a 28 px slot. Registered as a Jinja
# global so base.html can use it without each route threading it through.
try:
    templates.env.globals['topbar_logo'] = 'data:image/png;base64,' + base64.b64encode(
        (Path(__file__).parent / 'topbar_logo.png').read_bytes()
    ).decode('ascii')
except Exception:
    templates.env.globals['topbar_logo'] = ''

# Favicons / PWA manifest live under web/favicons/ (tracked — NOT the gitignored
# webapp/ build dir) and are served by the app at their conventional root paths.
# The reverse proxy routes unmatched root paths here (see config/Caddyfile,
# config/nginx.conf), so these resolve at /favicon.ico etc.
_FAVICON_DIR = Path(__file__).parent / 'favicons'
_FAVICON_FILES = {
    'favicon.ico': 'image/x-icon',
    'favicon.svg': 'image/svg+xml',
    'favicon-96x96.png': 'image/png',
    'apple-touch-icon.png': 'image/png',
    'web-app-manifest-192x192.png': 'image/png',
    'web-app-manifest-512x512.png': 'image/png',
    'site.webmanifest': 'application/manifest+json',
}


def _make_favicon_route(filename: str, media_type: str):
    async def _serve():
        return FileResponse(_FAVICON_DIR / filename, media_type=media_type)
    return _serve


for _fav_name, _fav_media in _FAVICON_FILES.items():
    router.add_api_route(f"/{_fav_name}", _make_favicon_route(_fav_name, _fav_media),
                         methods=["GET"], include_in_schema=False)


# ── API helpers ────────────────────────────────────────────────────────────────

# Shared-host switch (GitLab #97), read once. ``local_tools_trusted: false`` means identity headers
# only count when the proxy vouches for them with X-Anthive-Proxy. With the switch off (single-user
# mode) any peer can claim any identity, as before. Tests set both caches.
_identity_requires_proxy_cfg: list = []     # [bool] once read
_proxy_secret_cfg: list = []                # [str] once resolved, only when the switch is on


def _identity_requires_proxy() -> bool:
    """Whether identity headers need the proxy voucher on this host."""
    if not _identity_requires_proxy_cfg:
        try:
            from config import load_config  # noqa: PLC0415
            cfg = load_config()
        except Exception:  # config unavailable (tests import this module bare)
            cfg = None
        _identity_requires_proxy_cfg.append(dataset_access.identity_requires_proxy(cfg))
    return _identity_requires_proxy_cfg[0]


def _proxy_secret() -> str:
    """The proxy secret, resolved once and never when the switch is off (a container may have no
    writable state dir)."""
    if not _proxy_secret_cfg:
        from config import get_proxy_secret  # noqa: PLC0415
        _proxy_secret_cfg.append(get_proxy_secret())
    return _proxy_secret_cfg[0]


class IdentityGuardMiddleware:
    """Pure ASGI middleware (GitLab #97): on a shared host answer 401 to any request that carries
    identity headers without a valid ``X-Anthive-Proxy``, on every route. Requests without identity
    headers (anonymous visitors) pass. Header values are never logged."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket') or not _identity_requires_proxy():
            await self.app(scope, receive, send)
            return
        from starlette.datastructures import Headers  # noqa: PLC0415
        from starlette.responses import PlainTextResponse  # noqa: PLC0415
        headers = Headers(scope=scope)
        if (dataset_access.carries_identity(headers)
                and not dataset_access.identity_is_vouched(headers, proxy_secret=_proxy_secret())):
            if scope['type'] == 'websocket':
                await send({'type': 'websocket.close', 'code': 1008})
                return
            await PlainTextResponse('identity headers without proxy credentials',
                                    status_code=401)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _api_get(api_url: str, path: str, headers: Optional[Dict[str, str]] = None,
             timeout: float = 15) -> Any:
    """GET request to the ant-serve API, on behalf of the current visitor. On a shared host a call
    that forwards Remote-User or Remote-Groups also carries the proxy voucher."""
    url = f"{api_url.rstrip('/')}{path}"
    forwarded = _forwarded_identity()
    forwarded.update(headers or {})
    if (any(name.lower() in ('remote-user', 'remote-groups') for name in forwarded)
            and _identity_requires_proxy()):
        forwarded[dataset_access.PROXY_HEADER] = _proxy_secret()
    response = requests.get(url, timeout=timeout, headers=forwarded or None)
    response.raise_for_status()
    return response.json()


# Identity headers the proxy sets from the SSO session. Forwarded on the few
# server-side fetches whose answer depends on who asks (for example the
# facet mapping, which shows obs_hidden author columns to admins only).
_IDENTITY_HEADERS = ('Remote-User', 'Remote-Groups')


def _api_get_as_user(request: Request, api_url: str, path: str,
                     timeout: Optional[float] = None) -> Any:
    """``_api_get`` on behalf of the signed-in user (identity headers kept)."""
    headers = {name: request.headers[name] for name in _IDENTITY_HEADERS
               if request.headers.get(name)}
    kwargs: Dict[str, Any] = {}
    if headers:
        kwargs['headers'] = headers
    if timeout is not None:
        kwargs['timeout'] = timeout
    return _api_get(api_url, path, **kwargs)


def _api_url(request: Request) -> str:
    return request.app.state.api_url


# TTL for the genesets-availability probe: cache True for 60 s, False for 5 s.
# This means a startup race self-heals within 5 s on the next request without
# requiring a browse restart.
_GENESETS_TTL_TRUE = 60.0
_GENESETS_TTL_FALSE = 5.0

# Max distinct values before we suppress the Categorical-tab plot links and
# top-N breakdown for a column. High-cardinality categoricals (e.g. ant_donor
# with ~460 donors, barcode with n_cells values, ant_author_cluster with
# hundreds of dataset-specific labels) produce useless bar charts and don't
# fit the page. The column stays filterable through the search box; only the
# inline plot affordance and top-N cell go away above this threshold.
CATEGORICAL_PLOT_MAX_DISTINCT = 50

# Above that limit the Categorical tab lists the most common values instead (count and share), from the same
# /obs_summary call (top_n is one GROUP BY per view server side, memoised; never every category).
CATEGORICAL_TOP_LIST_N = 15
# /obs_summary counts distinct values exactly up to this many and estimates above it (lib/anthive_db.py
# _OBS_SUMMARY_EXACT_UNIQUE_LIMIT); the tab writes "about" above it.
OBS_SUMMARY_EXACT_UNIQUE_LIMIT = 5000

# Column names whose values may identify donors (or animals, samples, multiplexing hashtags). Their values are not
# listed in the Categorical tab's top list; only the count is shown. Deliberately broad: a missed donor column is
# worse than a sample or batch column without its list. The page also hides any column whose listed values contain
# a value of a donor column (Mac_anno_batch 'NPH_899' in F26/ACC).
_DONOR_LIKE_COLUMN = re.compile(
    r'donor|patient|individual|subject|participant|projid|proj_id|^case$|case[_.]?id|brain[_.]?(?:id|code|bank)|'
    r'specimen|pup|mouse|animal|'
    r'sample|batch|orig\.?ident|hto|hashtag', re.I)
_REPLICATE_NOUNS = {'donor': 'donors', 'animal': 'animals', 'sample': 'samples'}


def _categorical_value_policy(info: Dict[str, Any], categorical_columns: List[str]) -> Dict[str, Any]:
    """What the Categorical tab may list for a column with more values than CATEGORICAL_PLOT_MAX_DISTINCT.

    ``donor_columns`` (lower case) are the donor identifier columns (ant_donor, ant_donor_uid and the replicate
    column): only their count is shown, as "<n> donors" (or animals, samples for the replicate column).
    ``donor_like_columns`` are other columns whose name suggests identifiers (``_DONOR_LIKE_COLUMN``): count only.
    The values of the donor columns also go to the page's overlap check (in dataset.html)."""
    present = {str(column).lower(): str(column) for column in categorical_columns}
    replicate = str(info.get('replicate_column') or '').lower()
    nouns: Dict[str, str] = {}
    for column in DONOR_COLUMNS:
        if column in present:
            nouns[column] = 'donors'
    if replicate and replicate in present:
        nouns[replicate] = _REPLICATE_NOUNS.get(str(info.get('replicate_unit') or ''), 'donors')
    donor_like = sorted(name for name in present if name not in nouns and _DONOR_LIKE_COLUMN.search(name))
    return {
        'plot_max_distinct': CATEGORICAL_PLOT_MAX_DISTINCT,
        'top_n': CATEGORICAL_TOP_LIST_N,
        'exact_unique_limit': OBS_SUMMARY_EXACT_UNIQUE_LIMIT,
        'donor_columns': nouns,
        'donor_like_columns': donor_like,
    }


def _probe_genesets_once(api_url: str) -> bool:
    """Probe /genesets on ant-serve; return True iff it responds 200.

    Args:
        api_url: Base URL for the ant-serve REST API.

    Returns:
        True when the geneset store is reachable and configured.
    """
    try:
        resp = requests.get(f"{api_url.rstrip('/')}/genesets", timeout=3)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def refresh_genesets_available(app_state) -> bool:
    """Update ``app_state.genesets_available`` with a TTL-cached probe.

    Caches True for 60 s and False for only 5 s so a startup race (browse
    boots before ant-serve is ready) self-heals on the next page load.

    Args:
        app_state: The FastAPI ``app.state`` object; reads and writes
            ``genesets_available``, ``_genesets_probe_ts``, and ``api_url``.

    Returns:
        The (possibly refreshed) boolean availability value.
    """
    now = time.monotonic()
    last_ts: float = getattr(app_state, '_genesets_probe_ts', 0.0)
    current: bool = getattr(app_state, 'genesets_available', False)

    ttl = _GENESETS_TTL_TRUE if current else _GENESETS_TTL_FALSE
    if now - last_ts >= ttl:
        current = _probe_genesets_once(app_state.api_url)
        app_state.genesets_available = current
        app_state._genesets_probe_ts = now

    return current


def _reports(request: Request) -> list:
    return getattr(request.app.state, 'reports', [])


# On-disk root of the .md / .h5ad.mus / .h5ad files. Used to read frontmatter
# fields ant-serve doesn't currently expose (publication_status) and to stat
# dataset files for the on-disk-mtime fallback in _dataset_date. Also serves
# per-collection static/ downloads (see _group_static_files below).
try:
    from config import get_data_folder as _get_data_folder
    _H5ADSTORE_ROOT = _get_data_folder()
except Exception:  # config unavailable (tests import this module bare)
    _H5ADSTORE_ROOT = Path(__file__).parent.parent / 'data' / 'h5adstore'


# ── misc helpers ───────────────────────────────────────────────────────────────

_PATH_PARAM_BAD = re.compile(r'[?#%\\\x00-\x1f\x7f]')
_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')


def _path_param(value: str) -> str:
    """A path parameter of a page route, as Starlette already decoded it once (GitLab #72).

    It is not unquoted a second time (``%253F`` used to become ``?``) and it goes into API paths
    as is, so values that would change the API path are refused with a 404: ``?``, ``#``, ``%``,
    backslash, control characters and ``.`` / ``..`` segments. Dataset and collection ids never
    hold them.
    """
    from fastapi import HTTPException  # noqa: PLC0415
    if not value or _PATH_PARAM_BAD.search(value) or any(part in ('.', '..') for part in value.split('/')):
        raise HTTPException(status_code=404, detail="not found")
    return value


def _as_list(value) -> list:
    """Normalise a scalar-or-list field to a Python list."""
    if not value:
        return []
    return value if isinstance(value, list) else [value]


def _safe_links(value) -> list:
    """The ``link`` field of a dataset as a list of safe hrefs (safe_markdown.safe_href); unsafe ones
    (``javascript:``, ``data:``, protocol-relative and the like) are dropped. Depositors write these."""
    return [href for href in (safe_markdown.safe_href(str(item)) for item in _as_list(value)) if href]


# Embeddings that are scVI / PCA / other latent spaces produce dense-blob
# scatter plots and are not useful for the visual chip row on the dataset
# page. Filter them out. Keep UMAP / tSNE / FDG / diffmap / pymde / spatial /
# custom names.
_LATENT_EMBEDDING_RE = re.compile(
    r'^(x_)?(pca|scvi|scanvi|harmony|bbknn|latent|hvg|counts_pca)($|_)',
    re.IGNORECASE,
)


def _is_visual_embedding(name: str) -> bool:
    """True when this obsm key is a meaningful 2D layout to plot; False for
    latent spaces (X_scVI, X_pca, scvi_latents, latent_z, X_harmony, …)."""
    if not name:
        return False
    return _LATENT_EMBEDDING_RE.match(str(name)) is None


# When a microglia dataset has no precomputed top_genes, fall back to this
# curated list of canonical microglia markers so the Explore chip row still
# has something clickable. The template labels the section as "generic"
# markers so we're not implying they're this dataset's own signature.
_MICROGLIA_MARKER_FALLBACK = [
    "CX3CR1", "P2RY12", "TMEM119", "C1QA", "C1QB", "C1QC", "CSF1R",
    "ITGAM", "AIF1", "TREM2", "TYROBP", "HEXB", "CST3", "CTSD",
    "APOE", "SPP1", "GPNMB", "IL1B", "TNF", "FCGR3A",
]

_ASTROCYTE_MARKER_FALLBACK = [
    "GFAP", "AQP4", "S100B", "ALDH1L1", "SLC1A2", "SLC1A3", "GJA1",
    "SOX9", "VIM", "GLUL", "FGFR3", "MLC1", "CLU", "APOE", "SPARCL1",
    "CD44", "MFGE8", "MERTK", "HES5", "AGT",
]

_NEURON_MARKER_FALLBACK = [
    "RBFOX3", "SNAP25", "SYP", "MAP2", "NEFL", "NEFM", "NEFH", "TUBB3",
    "SYT1", "VAMP2", "GRIA1", "GRIN1", "SLC17A7", "GAD1", "GAD2", "DLG4",
    "CAMK2A", "HOMER1", "NEUROD2", "STMN2",
]

_MICROGLIA_CELLTYPE_TERMS = {"microglial cell", "microglia"}
_ASTROCYTE_CELLTYPE_TERMS = {"astrocyte", "astrocytes"}
_NEURON_CELLTYPE_TERMS   = {"neuron", "neurons", "gabaergic neuron",
                            "glutamatergic neuron", "cortical neuron"}


def _resolve_gene_panel(top_genes, cell_type_term):
    """Return (genes: List[str], source: str) for the Genes tab.

    Args:
        top_genes: Curated marker list (may be empty/None).
        cell_type_term: Either a single cell-type string, a list of strings
            (from `.mus` files that store comma-separated types), or None.
            The value is coerced to strings and each candidate is checked
            against the microglia / astrocyte / neuron term sets — the first
            matching entry picks the fallback source.

    Returns:
        Tuple of (list of gene symbols, source label). ``source`` ∈
        ``{'precomputed', 'microglia_fallback', 'astrocyte_fallback',
        'neuron_fallback', 'none'}``.
    """
    if top_genes:
        return list(top_genes), 'precomputed'

    # `.mus` files may carry cell_type as a JSON list (comma-separated types
    # in CellxGene-imported datasets). Normalise to an iterable of strings.
    if cell_type_term is None:
        candidates: List[str] = []
    elif isinstance(cell_type_term, list):
        candidates = [str(entry) for entry in cell_type_term if entry]
    else:
        candidates = [str(cell_type_term)]

    for term in candidates:
        lowered = term.strip().lower()
        if not lowered:
            continue
        if lowered in _MICROGLIA_CELLTYPE_TERMS:
            return list(_MICROGLIA_MARKER_FALLBACK), 'microglia_fallback'
        if lowered in _ASTROCYTE_CELLTYPE_TERMS:
            return list(_ASTROCYTE_MARKER_FALLBACK), 'astrocyte_fallback'
        if lowered in _NEURON_CELLTYPE_TERMS:
            return list(_NEURON_MARKER_FALLBACK), 'neuron_fallback'
    return [], 'none'


# Embed a live plot thumbnail in markdown with a compact scheme:
#     ![caption](plot:GEOM?param=value&...)
# On a dataset page the target dataset is implicit; in collection markdown (or
# to reference another dataset) add ``&db=<group>/<file>``. The rendered markdown
# is post-processed here: the <img> becomes a clickable thumbnail whose src is
# the plot PNG endpoint (small width/height/dpi injected if absent) wrapped in a
# link to the full interactive plot page. Authors get the token from the plot
# page's "copy thumbnail" button, so they never hand-write it.
_PLOT_IMG_RE = re.compile(r'<img\b[^>]*\bsrc="plot:([^"]*)"[^>]*>', re.IGNORECASE)
_PLOT_ALT_RE = re.compile(r'\balt="([^"]*)"', re.IGNORECASE)
_PLOT_THUMB_DEFAULTS = {'width': '4', 'height': '3', 'dpi': '80'}


def _store_markdown(text: Optional[str]) -> str:
    """HTML of a markdown body from the store or the library (dataset .md, collection index.md, gene set and paper
    notes). Deposits write some of these (a dataset's seed .md, a collection's index.md, paper notes), so every body
    goes through safe_markdown: raw HTML off, the link allowlist, no images but plot thumbnails (security review
    round 3; the store's curated bodies use no raw HTML)."""
    return safe_markdown.render(text, demote_headings=False, allow_plot_images=True)


def _comparable_text(value: Optional[str]) -> str:
    """Lower-case plain text of a markdown or HTML snippet: tags, markdown markers, quotes and whitespace runs
    removed, entities decoded. Only for telling whether two texts say the same thing."""
    text = html_lib.unescape(re.sub(r'<[^>]*>', ' ', str(value or '')))
    text = re.sub(r'[`*_#>\[\]"\'\u2018\u2019\u201c\u201d]', '', text)
    return re.sub(r'\s+', ' ', text).strip().lower()


def _text_covered_by(short_text: str, long_text: str) -> bool:
    """True when ``short_text`` (already ``_comparable_text``) is inside ``long_text`` or nearly so: at least 90 percent of
    its characters fall in blocks that match ``long_text`` in order. The near case catches a description that is a
    later edit of a body paragraph (F26/PFC: the same paragraph plus a sentence). Texts under 40 characters must be
    contained exactly."""
    if not short_text:
        return True
    if short_text in long_text:
        return True
    if len(short_text) < 40 or len(short_text) > 20000 or len(long_text) > 20000:
        return False
    matcher = difflib.SequenceMatcher(None, short_text, long_text, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks() if block.size >= 8)
    return matched >= 0.9 * len(short_text)


def _overview_markdown(description: Optional[str], body_md: Optional[str]) -> Optional[str]:
    """Markdown for the dataset Overview tab: the .md ``description`` key first, then the body.
    The top of the page never shows either (Mark's decision, 2026-10-22). Deposits often write one paragraph to
    both, sometimes edited in one place only, so: a description the body already holds is dropped (body only);
    otherwise every body paragraph the description already holds is dropped. None when both are empty."""
    description = (description or '').strip()
    body_md = (body_md or '').strip()
    if not description or not body_md:
        return description or body_md or None
    short_description = _comparable_text(_store_markdown(description))
    if _text_covered_by(short_description, _comparable_text(_store_markdown(body_md))):
        return body_md
    kept_paragraphs = [paragraph for paragraph in re.split(r'\n\s*\n', body_md)
                       if paragraph.strip()
                       and not _text_covered_by(_comparable_text(_store_markdown(paragraph)), short_description)]
    return '\n\n'.join([description] + kept_paragraphs)


def _expand_plot_thumbnails(html_text: Optional[str], default_db: Optional[str] = None) -> Optional[str]:
    """Rewrite ``<img src="plot:GEOM?QUERY">`` into a clickable plot thumbnail.

    No-op for images without the ``plot:`` scheme, and leaves the tag untouched
    if no dataset can be resolved (no ``db=`` and no ``default_db``)."""
    if not html_text or 'src="plot:' not in html_text:
        return html_text

    def _sub(match: "re.Match") -> str:
        tag = match.group(0)
        raw = html_lib.unescape(match.group(1))          # 'GEOM?QUERY' (&amp; → &)
        alt_match = _PLOT_ALT_RE.search(tag)
        alt = html_lib.unescape(alt_match.group(1)) if alt_match else ''      # escaped once below, not twice
        geom, _, query_string = raw.partition('?')
        geom = geom.strip()
        if not geom:
            return tag
        params = dict(parse_qsl(query_string, keep_blank_values=False))
        db_id = (params.pop('db', '') or default_db or '').strip()
        params.pop('format', None)
        if '/' not in db_id:
            # unresolved dataset (collection markdown without &db=…) → guide, not a broken img
            return ('<span class="muted" style="font-size:12px">[plot thumbnail needs '
                    '<code>&amp;db=group/file</code>]</span>')
        group, file = db_id.split('/', 1)
        group_q, file_q, geom_q = url_quote(group, safe=''), url_quote(file, safe=''), url_quote(geom, safe='')
        # interactive-page link keeps the author's params verbatim
        page_query = urlencode(params)
        # thumbnail image: author's params + small-size defaults + png
        img_params = dict(params)
        for key, value in _PLOT_THUMB_DEFAULTS.items():
            img_params.setdefault(key, value)
        img_params['format'] = 'png'
        src = f"/api/databases/{group_q}/{file_q}/plot/{geom_q}?{urlencode(img_params)}"
        href = f"/browse/{group_q}/{file_q}/plot/{geom_q}" + (f"?{page_query}" if page_query else '')
        esc = lambda value: html_lib.escape(value, quote=True)
        return (f'<a href="{esc(href)}" class="md-plot-link" title="open interactive plot">'
                f'<img class="md-plot-thumb" src="{esc(src)}" alt="{esc(alt)}" loading="lazy"></a>')

    return _PLOT_IMG_RE.sub(_sub, html_text)


# Module-score column classification.
#
# Score sidecar columns show up in /info's numerical obs list under one of
# these name conventions (see lib/anthive_db._score_col_name):
#   scanpy/geneset : "Sierksma2025::WGCNA::Brown_Lysosome"
#   starcat        : "starcat__MICROGLIA_V1__DAM_pos"
#   ucell          : "ucell__Sierksma2025/WGCNA__Brown_Lysosome"
#   aucell         : "aucell__Sierksma2025/WGCNA__Brown_Lysosome"  (legacy,
#                    folded into ucell on read since 2026-08-26 — the parquet
#                    layer still tolerates it but the UI never surfaces it)
#
# _classify_score_column parses one column name; _group_module_scores
# collapses a full list into a per-module structure exposing which methods
# actually scored it on this dataset, so the dataset page can render a
# unified "module scores" table with per-method chips.

_STARCAT_PREFIX = 'starcat__'
_AUCELL_PREFIX = 'aucell__'
_UCELL_PREFIX = 'ucell__'


def _classify_score_column(col: str) -> Optional[Dict[str, str]]:
    """Return {method, catalog, module} for a score column, else None.

    ``catalog`` is the human-facing catalog id (``Sierksma2025/WGCNA`` or
    ``MICROGLIA_V1``); ``module`` is the module / program name.

    Legacy ``aucell__`` columns are silently folded into the ``ucell`` method
    so the UI only ever surfaces one rank-based method label.
    """
    if col.startswith(_STARCAT_PREFIX):
        rest = col[len(_STARCAT_PREFIX):]
        catalog, sep, module = rest.rpartition('__')
        if not sep or not catalog or not module:
            return None
        return {'method': 'starcat', 'catalog': catalog, 'module': module}
    if col.startswith(_UCELL_PREFIX):
        rest = col[len(_UCELL_PREFIX):]
        catalog, sep, module = rest.rpartition('__')
        if not sep or not catalog or not module:
            return None
        return {'method': 'ucell', 'catalog': catalog, 'module': module}
    if col.startswith(_AUCELL_PREFIX):
        rest = col[len(_AUCELL_PREFIX):]
        catalog, sep, module = rest.rpartition('__')
        if not sep or not catalog or not module:
            return None
        # Legacy aucell rows fold into ucell for display. The raw column
        # name is still what the caller uses to plot, so we keep it as-is
        # if a consumer walks back to it, but the method label is ucell.
        return {'method': 'ucell', 'catalog': catalog, 'module': module}
    # scanpy / geneset: "<study>::<experiment>::<module>"
    parts = col.split('::')
    if len(parts) == 3 and all(p for p in parts):
        return {
            'method': 'scanpy',
            'catalog': f"{parts[0]}/{parts[1]}",
            'module': parts[2],
        }
    return None


def _group_module_scores(numerical_cols: List[str]) -> Dict[str, Any]:
    """Group score columns by (catalog, module).

    Returns a dict with:
      - ``modules``: list of {catalog, module, key, methods}. ``methods`` maps
        one of ``scanpy|starcat|ucell`` to the actual obs-column name.
      - ``non_score_cols``: list of column names that are NOT module scores
        (native numerical obs, n_counts, pseudotime, and so on).
      - ``method_counts``: {method: int} number of modules scored by that method.
    """
    by_key: Dict[tuple, Dict[str, Any]] = {}
    non_score: List[str] = []
    for col in numerical_cols:
        info = _classify_score_column(col)
        if info is None:
            non_score.append(col)
            continue
        key = (info['catalog'], info['module'])
        entry = by_key.setdefault(key, {
            'catalog': info['catalog'],
            'module':  info['module'],
            'key':     f"{info['catalog']}/{info['module']}",
            'methods': {},
        })
        entry['methods'][info['method']] = col

    # Deterministic order: catalog then module.
    modules = sorted(by_key.values(), key=lambda m: (m['catalog'].lower(), m['module'].lower()))
    counts = {
        'scanpy':  sum(1 for m in modules if 'scanpy'  in m['methods']),
        'starcat': sum(1 for m in modules if 'starcat' in m['methods']),
        'ucell':   sum(1 for m in modules if 'ucell'   in m['methods']),
    }
    return {
        'modules':        modules,
        'non_score_cols': non_score,
        'method_counts':  counts,
    }


def _accession_url(accession: str) -> Optional[str]:
    """Return a browse URL for a known accession prefix, else None."""
    s = str(accession).upper()
    if s.startswith(('GSE', 'GSM', 'GPL')):
        return f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={accession}"
    if s.startswith(('PRJNA', 'PRJEB')):
        return f"https://www.ncbi.nlm.nih.gov/bioproject/{accession}"
    if s.startswith(('E-MTAB', 'E-GEOD')):
        return f"https://www.ebi.ac.uk/biostudies/arrayexpress/studies/{accession}"
    return None


def format_number(value: float) -> str:
    """Format a number for display."""
    if value == 0:
        return "0"
    abs_value = abs(value)
    if abs_value >= 1e6 or (abs_value < 1e-3 and abs_value != 0):
        return f"{value:.2e}"
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}.0"
    if abs_value >= 100:
        return f"{value:,.1f}"
    elif abs_value >= 10:
        return f"{value:,.2f}"
    elif abs_value >= 1:
        return f"{value:,.3f}"
    return f"{value:,.4f}"


# ── metadata summary helpers ───────────────────────────────────────────────────

_ORGANISM_ABBREV = {
    'human': 'Hs', 'homo sapiens': 'Hs',
    'mouse': 'Mm', 'mus musculus': 'Mm',
    'rat': 'Rn', 'rattus norvegicus': 'Rn',
    'zebrafish': 'Dr', 'danio rerio': 'Dr',
    'drosophila': 'Dm', 'drosophila melanogaster': 'Dm',
    'macaque': 'Mf', 'rhesus macaque': 'Mf', 'macaca fascicularis': 'Mf',
    'c. elegans': 'Ce', 'caenorhabditis elegans': 'Ce',
}

_TECHNOLOGY_ABBREV = {
    '10x_chromium': '10x', '10x': '10x', '10x chromium': '10x',
    '10x_chromium_3p_v2': '10x v2', '10x_chromium_3p_v3': '10x v3',
    '10x_chromium_5p': '10x 5p', '10x_flex': 'Flex', '10x_multiome': 'multi',
    '10x_visium': 'vis', '10x_xenium': 'xen',
    '10x_scrna': '10x', '10x_snrna': '10x-sn',
    'smart-seq2': 'SS2', 'smartseq2': 'SS2', 'smart_seq2': 'SS2',
    'smart-seq3': 'SS3', 'cel-seq2': 'CEL2',
    'parse_evercode': 'Parse', 'bd_rhapsody': 'BD',
    'mars-seq': 'MARS', 'microwell-seq': 'µwell',
    'visium': 'vis',
    'xenium': 'xen',
    'multiome': 'mult',
    'snrna-seq': 'snRNA', 'snrna_seq': 'snRNA', 'snrna-seq (10x)': 'snRNA',
    'scrna-seq': 'scRNA', 'scrna_seq': 'scRNA',
    'slide-seq': 'slide', 'slide_seq': 'slide', 'slide-tag': 'slide',
    'slide-seqv2': 'slide2', 'slide-tags': 'slide',
    'proteomics': 'prot', 'mass-spectrometry': 'MS',
    'novast': 'NovaST',
    'bulk_rna-seq': 'bulk',
    'merfish': 'MER', 'cosmx': 'CosMx', 'stereo-seq': 'Stereo',
}

# Cell-type abbreviations — match the mus joint vocab (Cell Ontology labels).
# Keys are lower-cased to match _summarize_meta_field's lookup.
_CELLTYPE_ABBREV = {
    'microglial cell': 'MG',
    'macrophage': 'MΦ',
    'dendritic cell': 'DC',
    'monocyte': 'Mono',
    'astrocyte': 'Astro',
    'oligodendrocyte': 'Oligo',
    'oligodendrocyte precursor cell': 'OPC',
    'neuron': 'Neu',
    'excitatory neuron': 'ExN',
    'inhibitory neuron': 'InN',
    'endothelial cell': 'Endo',
    'pericyte': 'Peri',
    'fibroblast': 'Fibro',
    'ependymal cell': 'Epend',
    'vascular leptomeningeal cell': 'VLMC',
    'myeloid cell': 'Myel',
    'glial cell': 'Glia',
    'mixed': 'mix',
}

# Tissue / brain-region abbreviations — UBERON-aligned mus vocab.
_TISSUE_ABBREV = {
    'brain': 'brain',
    'cortex': 'ctx',
    'prefrontal cortex': 'PFC',
    'dorsolateral prefrontal cortex': 'DLPFC',
    'motor cortex': 'M1',
    'occipital cortex': 'OC',
    'temporal cortex': 'TC',
    'parietal cortex': 'PC',
    'middle temporal gyrus': 'MTG',
    'angular gyrus': 'AG',
    'entorhinal cortex': 'EC',
    'midtemporal cortex': 'midTC',
    'occipitotemporal cortex': 'OTC',
    'hippocampus': 'Hipp',
    'striatum': 'Str',
    'basal ganglia': 'BG',
    'caudate nucleus': 'caud',
    'thalamus': 'Thal',
    'hypothalamus': 'HyTh',
    'cerebellum': 'Cb',
    'cerebellar microglia aging': 'Cb',  # quirk
    'midbrain': 'MB',
    'brainstem': 'BS',
    'substantia nigra': 'SN',
    'facial nucleus': 'fNuc',
    'olfactory bulb': 'OB',
    'corpus callosum': 'CC',
    'white matter': 'WM',
    'white matter of frontal lobe': 'WMf',
    'white matter of occipital lobe': 'WMo',
    'white matter of parietal lobe': 'WMp',
    'white matter of temporal lobe': 'WMt',
    'white matter of cerebellum': 'WMc',
    'cervical spinal cord white matter': 'cSC-WM',
    'subventricular zone': 'SVZ',
    'spinal cord': 'SpC',
    'cortical layer 2/3': 'L2/3',
    'grey matter': 'GM',
    'tumor': 'tum',
    # Non-CNS
    'blood': 'blood',
    'bone marrow': 'BM',
    'lung': 'lung',
    'liver': 'liver',
    'kidney': 'kid',
    'heart': 'heart',
    'retina': 'retina',
    'skin': 'skin',
    'csf': 'CSF',
    # Brodmann
    'brodmann (1909) area 4':  'BA4',
    'brodmann (1909) area 7':  'BA7',
    'brodmann (1909) area 9':  'BA9',
    'brodmann (1909) area 17': 'BA17',
}

# Disease abbreviations — MONDO-aligned mus vocab.
_DISEASE_ABBREV = {
    'normal': 'norm',
    'alzheimer disease': 'AD',
    'parkinson disease': 'PD',
    'amyotrophic lateral sclerosis': 'ALS',
    'multiple sclerosis': 'MS',
    'huntington disease': 'HD',
    'frontotemporal dementia': 'FTD',
    'down syndrome': 'DS',
    'autism spectrum disorder': 'ASD',
    'schizophrenia': 'SCZ',
    'glioma': 'glioma',
    'glioblastoma': 'GBM',
    'covid-19': 'COVID',
    'viral encephalitis': 'VE',
    'hippocampal sclerosis': 'HS',
    'focal cortical dysplasia': 'FCD',
    "leukoencephalopathy, diffuse hereditary, with spheroids 1": 'LDHS1',
}

# Suspension type — distinguishes whole-cell vs nuclei vs non-cellular
_SUSPENSION_ABBREV = {
    'cell': 'cell',
    'nucleus': 'nucl',
    'na': '—',
}

# Access — small icon: 🔒 internal (lab-private), 🌐 public (shareable).
_ACCESS_ABBREV = {
    'internal': '🔒',
    'public': '🌐',
}

# Source — internal/external (lab-generated vs imported from elsewhere).
# Emoji fallback: 🧪 (test tube) for lab-generated; ↓ (arrow) for imported.
# Matches the inline-SVG glyph used in `_ACCESS_SVG_INTERNAL` — a lab beaker,
# NOT a house (which read as a "home" link).
_SOURCE_ABBREV = {
    'internal': '🧪',
    'external': '↓',
}
# Source in words: the stored 'internal' is about where the data came from, not who may see it.
_SOURCE_WORDS = {'internal': 'lab-generated', 'external': 'imported'}


# ── dataset status: visibility, agreement, owner (doc/DESIGN_dataset_status.md) ──
# The API (GET /databases, /databases/{id}/info) carries `visibility` (private / public, derived from `access`),
# `agreement`, `agreement_class` (open / restricted), `agreement_ref` and `owner`. The stored access value stays
# `internal`; every user-facing text says "private". An older API without these fields still renders: the
# visibility is derived from `access` here, the others read "not set".
STATUS_NOT_SET = 'not set'
_AGREEMENT_LABELS = {
    'open': 'open licence',
    'cellxgene': 'CellxGene',
    'synapse': 'Synapse DUA',
    'vib': 'VIB owned',
    'kuleuven': 'KU Leuven',
    'mta': 'MTA',
}
_AGREEMENT_TIPS = {
    'open': 'Published under an open licence.',
    'cellxgene': 'Downloaded from CellxGene Discover.',
    'synapse': 'Held under the data use agreement of Synapse and the AD Knowledge Portal.',
    'vib': 'VIB owned data.',
    'kuleuven': 'KU Leuven owned data.',
    'mta': 'Held under a material transfer or data sharing agreement.',
}
# Fallback class when the API does not send agreement_class; an unknown agreement counts as restricted.
_OPEN_AGREEMENTS = {'open', 'cellxgene'}
_VISIBILITY_TIPS = {
    'private': 'A private dataset is for the people who sign in to this site. Do not pass the data on.',
    'public': 'A public dataset may be shown to anyone and shared outside the lab.',
}
# Access tier (since 2.54.0, doc/DESIGN_dataset_status.md "Access tier"): the API's `access_tier`, derived once in
# lib/dataset_status.access_tier. The web UI only reads it. An older API without the field: public datasets read
# Public and every other dataset reads Private, the careful tier (never guessed as Internal here).
ACCESS_TIERS = ('public', 'internal', 'private')
TIER_LABELS = {'public': 'Public', 'internal': 'Internal', 'private': 'Private'}
TIER_TIPS = {
    'public': 'Public. Open to anyone; may be shared outside the lab.',
    'internal': "Internal. The lab's own or openly licensed data, kept to the people who sign in to this site. "
                'Fine to discuss inside the lab; unpublished.',
    'private': 'Private. Third-party data under an agreement (for example a Synapse DUA or an MTA) or of unknown '
               'terms. Do not share outside this site; check the agreement before you show results.',
}
PI_TIP = 'The PI whose lab owns this data and answers for it on this site.'
PI_UNKNOWN_TIP = ('No PI is recorded for this data yet. Ask the site admin before you use it outside this site.')

# Multi-bucket sites (doc/DESIGN_multi_bucket.md): `served_from` ({'site': ...}) is present only on a dataset copied
# from another site; `available` is absent for true; `unavailable_reason` is missing, unreachable or forbidden.
UNAVAILABLE_TEXT = {
    'missing': 'The data files of this dataset were not found where they should be.',
    'unreachable': 'The storage that holds the data files of this dataset cannot be reached right now.',
    'forbidden': 'This site is not allowed to read the data files of this dataset.',
}
UNAVAILABLE_FALLBACK = 'The data files of this dataset cannot be read right now.'
DEVIATION_TEXT = {code: Markup(text) for code, text in {
    'source_data_changed': 'The owning site changed the data after this copy was made, so you may be looking at '
                           'older data. Copy again with <code>ant share copy --update</code> if you want the current data.',
    'source_terms_changed': 'The owning site changed the terms this dataset is held under (agreement, owner, licence '
                            'or access). Check them, and copy again with <code>ant share copy --update</code> if you want its terms.',
    'source_annotation_differs': 'The annotation here (organism, tissue, cell type and so on) differs from the '
                                 "owning site's, possibly because it was edited here. For information only; copy "
                                 "again with <code>ant share copy --update</code> if you want the owner's annotation.",
}.items()}


COPIED_SITE_TIP = ('The data of this dataset are held and maintained by site {site}. This site shows a copy of '
                   'its description, so the dataset cannot be annotated or changed here.')


def copied_from_site(db: Dict[str, Any]) -> str:
    """The site that holds a copied dataset's data (`served_from.site`), '' for a dataset of this site."""
    served_from = db.get('served_from')
    return _status_text(served_from.get('site')) if isinstance(served_from, dict) else ''


def copied_source(db: Dict[str, Any]) -> Dict[str, Any]:
    """What the badges of one dataset need: the owning site, availability and the admin-only data location."""
    site = copied_from_site(db)
    available = db.get('available') is not False
    reason = _status_text(db.get('unavailable_reason')).lower() if not available else ''
    location = db.get('data_location') if isinstance(db.get('data_location'), dict) else None
    return {
        'site': site,
        'site_tip': COPIED_SITE_TIP.format(site=site) if site else '',
        'available': available,
        'unavailable_reason': reason,
        'unavailable_tip': UNAVAILABLE_TEXT.get(reason, UNAVAILABLE_FALLBACK) if not available else '',
        'location': ({
            'bucket': _status_text(location.get('bucket')),
            'mode': _status_text(location.get('mode')),
            'deviations': [{'code': code, 'text': DEVIATION_TEXT.get(code) or str(code)}
                           for code in (location.get('source_deviations') or [])],
        } if location else None),
    }


def collection_source(status: Dict[str, Any]) -> Dict[str, Any]:
    """What the quiet badges of a collection card need, from ``collection_status``: one "from <site>" badge (several
    owning sites read "from 2 sites") when any dataset is a copy, and the number of unreadable datasets."""
    sites = status.get('copied_sites') or []
    label = sites[0] if len(sites) == 1 else (f'{len(sites)} sites' if sites else '')
    return {
        'site': label,
        'site_tip': ('Some datasets of this collection are held and maintained by ' + (
            f'site {sites[0]}' if len(sites) == 1 else 'other sites') + '. This site shows a copy of their description, '
            'so those datasets cannot be annotated or changed here.') if sites else '',
        'n_unavailable': int(status.get('n_unavailable') or 0),
        'unavailable_tip': ('The data files of some datasets in this collection cannot be read at the moment. '
                            'They stay listed, with their description and caveats.'),
    }


def skipped_ids(payload: Any) -> List[str]:
    """The dataset ids an API answer reports as left out because their data cannot be read now
    (``skipped_unavailable``); an empty list for anything else."""
    found = payload.get('skipped_unavailable') if isinstance(payload, dict) else None
    return [str(item) for item in found] if isinstance(found, list) else []


def _status_text(value: Any) -> str:
    """One trimmed string from a status field (a list is joined)."""
    if isinstance(value, (list, tuple)):
        return ', '.join(str(item).strip() for item in value if str(item or '').strip())
    return str(value if value is not None else '').strip()


def visibility_word(access: Any) -> str:
    """'public' for access public, 'private' for anything else (stored 'internal', missing, unknown)."""
    return 'public' if _status_text(access).lower() == 'public' else 'private'


def dataset_visibility(db: Dict[str, Any]) -> str:
    """The API's `visibility` when it sends one, else derived from `access`."""
    value = _status_text(db.get('visibility')).lower()
    return value if value in ('private', 'public') else visibility_word(db.get('access'))


def dataset_tier(db: Dict[str, Any]) -> str:
    """The access tier of one dataset: the API's `access_tier`, else public / private from the visibility."""
    value = _status_text(db.get('access_tier')).lower()
    if value in ACCESS_TIERS:
        return value
    return 'public' if dataset_visibility(db) == 'public' else 'private'


def agreement_label(value: Any) -> str:
    """Readable agreement ('synapse' -> 'Synapse DUA'); unknown values as they are, '' when missing."""
    text = _status_text(value)
    return _AGREEMENT_LABELS.get(text.lower(), text)


def owner_label(value: Any) -> str:
    """Readable lab name of an owner id ('de_strooper' -> 'De Strooper'); '' when missing."""
    text = _status_text(value)
    return ' '.join(part[:1].upper() + part[1:] for part in text.replace('_', ' ').split())


def dataset_status(db: Dict[str, Any]) -> Dict[str, Any]:
    """Everything the status line of one dataset shows (dataset page, collection table)."""
    visibility = dataset_visibility(db)
    agreement = _status_text(db.get('agreement'))
    agreement_class = _status_text(db.get('agreement_class')).lower()
    if agreement_class not in ('open', 'restricted'):
        agreement_class = ('open' if agreement.lower() in _OPEN_AGREEMENTS else 'restricted') if agreement else ''
    agreement_ref = _status_text(db.get('agreement_ref'))
    owner = _status_text(db.get('owner'))
    if agreement:
        agreement_tip = _AGREEMENT_TIPS.get(agreement.lower(), 'Held under an agreement this site does not list.')
        agreement_tip += (' The terms are open.' if agreement_class == 'open'
                          else ' The terms are restricted; read them before you share data or results.')
        if agreement_ref:
            agreement_tip += f' Its reference is {agreement_ref}.'
    else:
        agreement_tip = 'The terms this dataset is held under are not recorded yet.'
    tier = dataset_tier(db)
    return {
        'tier': tier,
        'tier_label': TIER_LABELS[tier],
        'tier_tip': TIER_TIPS[tier],
        'visibility': visibility,
        'visibility_label': visibility.capitalize(),
        'visibility_tip': _VISIBILITY_TIPS[visibility],
        'agreement': agreement,
        'agreement_label': agreement_label(agreement),
        'agreement_class': agreement_class,
        'agreement_ref': agreement_ref,
        'agreement_tip': agreement_tip,
        'owner': owner,
        'owner_label': owner_label(owner),
        'owner_tip': ('The lab that answers for this data on this site.' if owner
                      else 'The lab that answers for this data on this site is not recorded yet.'),
        'source': copied_source(db),
    }


def _count_labels(labels: List[str]) -> List[Dict[str, Any]]:
    """[{label, n}] most common first, 'not set' last."""
    counts: Dict[str, int] = defaultdict(int)
    for label in labels:
        counts[label or STATUS_NOT_SET] += 1
    return sorted(({'label': label, 'n': n} for label, n in counts.items()),
                  key=lambda item: (item['label'] == STATUS_NOT_SET, -item['n'], item['label'].lower()))


def tier_counts(tiers: List[str]) -> List[Dict[str, Any]]:
    """[{tier, label, tip, n}] of the tiers present, in the fixed order Public, Internal, Private."""
    counts: Dict[str, int] = defaultdict(int)
    for tier in tiers:
        counts[tier if tier in ACCESS_TIERS else 'private'] += 1
    return [{'tier': tier, 'label': TIER_LABELS[tier], 'tip': TIER_TIPS[tier], 'n': counts[tier]}
            for tier in ACCESS_TIERS if counts.get(tier)]


def collection_status(dbs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The mix of access tiers, visibility, agreements and owners over a collection's datasets, with counts.
    ``tiers`` in the fixed tier order; ``pis`` the owner labs most common first, a missing one as ''."""
    statuses = [dataset_status(db) for db in dbs]
    owners = _count_labels([s['owner_label'] for s in statuses])
    return {
        'n': len(statuses),
        'tiers': tier_counts([s['tier'] for s in statuses]),
        'visibility': _count_labels([s['visibility'] for s in statuses]),
        'agreements': _count_labels([s['agreement_label'] for s in statuses]),
        'owners': owners,
        'pis': [{'label': '' if item['label'] == STATUS_NOT_SET else item['label'], 'n': item['n']}
                for item in owners],
        'copied_sites': sorted({site for site in (copied_from_site(db) for db in dbs) if site}),
        'n_unavailable': sum(1 for db in dbs if db.get('available') is False),
    }


templates.env.globals['collection_source'] = collection_source
templates.env.globals['copied_site_tip'] = COPIED_SITE_TIP
templates.env.filters['agreement_label'] = agreement_label
templates.env.filters['owner_label'] = owner_label
templates.env.filters['visibility_word'] = visibility_word
templates.env.globals['visibility_tips'] = _VISIBILITY_TIPS
templates.env.globals['tier_labels'] = TIER_LABELS
templates.env.globals['tier_tips'] = TIER_TIPS
templates.env.globals['pi_tip'] = PI_TIP
templates.env.globals['pi_unknown_tip'] = PI_UNKNOWN_TIP


# ── unified access + publication-status icon ─────────────────────────────────
# One glyph replaces the old two-icon (access + source) system. Shape encodes
# access (public → globe, internal → lab beaker / Erlenmeyer flask); colour
# encodes publication_status (unpublished → muted red, published → muted
# green). The "internal" glyph used to be a house; that was read as a link to
# the home page, so it's now a lab beaker to signal "lab-generated" data.
# Container width is fixed so row alignment survives regardless of glyph.
#
# publication_status is NOT exposed by ant-serve (2026-08) — read it directly
# from the collection's ``data/h5adstore/<group>/index.md`` YAML frontmatter.
# One-line grep-parse; cached at import so we don't stat 60 files per request.

# Muted palette, subdued not saturated.
_PUB_COLOR_PUBLISHED   = '#335C67'    # deep teal (palette; matches topbar)
_PUB_COLOR_UNPUBLISHED = '#9E2A2B'    # muted red (palette)

# Inline SVG icons — a filled disc in the status colour with the access glyph
# drawn in WHITE on top. The disc uses fill:currentColor so callers still set
# the status colour via the outer span's `style="color:…"` (same contract as
# before). Colour-emoji fonts would override `color:` — this design keeps
# emoji-safe rendering.
# 16×16 viewBox; ap-icon container is 1em wide so alignment is stable.
_ACCESS_SVG_PUBLIC = (
    '<svg viewBox="0 0 16 16" width="1em" height="1em" '
    'aria-hidden="true">'
    # filled colored disc (fills the viewBox)
    '<circle cx="8" cy="8" r="8" fill="currentColor"/>'
    # globe glyph in white on top
    '<g fill="none" stroke="white" stroke-width="1.2" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<circle cx="8" cy="8" r="4.6"/>'
    '<ellipse cx="8" cy="8" rx="2.1" ry="4.6"/>'
    '<path d="M3.4 8 h9.2 M4.2 5.4 h7.6 M4.2 10.6 h7.6"/>'
    '</g>'
    '</svg>'
)
_ACCESS_SVG_INTERNAL = (
    '<svg viewBox="0 0 16 16" width="1em" height="1em" '
    'aria-hidden="true">'
    # filled colored disc
    '<circle cx="8" cy="8" r="8" fill="currentColor"/>'
    # Erlenmeyer (conical) lab flask in white on top:
    #   - short horizontal cap across the neck top
    #   - two vertical neck lines
    #   - triangular body flaring out to a wide base
    #   - a meniscus line partway up the body suggesting liquid level
    '<g fill="none" stroke="white" stroke-width="1.2" '
    'stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M6.2 3.6 h3.6"/>'
    '<path d="M6.6 3.6 v3.4 L4.0 12.4 h8.0 L9.4 7.0 V3.6"/>'
    '<path d="M5.3 9.6 h5.4"/>'
    '</g>'
    '</svg>'
)
_ACCESS_SVG = {'public': _ACCESS_SVG_PUBLIC, 'internal': _ACCESS_SVG_INTERNAL}


def _access_pub_icon(access: Optional[str], publication_status: Optional[str]) -> Dict[str, str]:
    """Return {svg, color, tooltip, access, publication} for the unified icon.

    Missing ``access`` defaults to ``internal`` (the safer default — a dataset
    without explicit access is not shareable). Missing ``publication_status``
    means "published" (unpublished must be explicitly set).

    The rendered glyph is inline SVG with ``fill: currentColor`` so CSS
    ``color:`` applies — color-emoji fonts would override it, which is the
    bug this replaces.
    """
    acc = (access or 'internal').lower()
    if acc not in _ACCESS_SVG:
        acc = 'internal'
    pub_raw = (publication_status or '').lower()
    unpublished = pub_raw == 'unpublished'
    svg = _ACCESS_SVG[acc]
    color = _PUB_COLOR_UNPUBLISHED if unpublished else _PUB_COLOR_PUBLISHED
    access_word = visibility_word(acc)   # 'public' / 'private' (stored value 'internal')
    pub_word = 'unpublished' if unpublished else 'published'
    return {
        'svg': svg,
        # Retain 'glyph' for backward compatibility — same SVG string.
        'glyph': svg,
        'color': color,
        'access': access_word,
        'publication': pub_word,
        # 'not public' rather than 'private': since 2.54.0 Private is one of the two non-public access tiers
        # (the tier badge next to the name says which); the icon only knows public or not.
        'tooltip': f"{'public' if access_word == 'public' else 'not public'} · {pub_word}",
    }


# ── technology classification ──────────────────────────────────────────────
# Map the many technology strings to a small set of top-level classes shown
# as a "Tech" column on the landing / folder pages. Keep this deliberately
# coarse — the fine-grained tech name is still in the abbrev chip and the
# tooltip; this is for grouping/filtering only.

_TECH_CLASS_MAP: Dict[str, str] = {
    # sc / sn RNA — single-cell / single-nucleus RNA
    '10x_chromium': 'sc/sn RNA',
    '10x': 'sc/sn RNA',
    '10x_chromium_3p_v2': 'sc/sn RNA',
    '10x_chromium_3p_v3': 'sc/sn RNA',
    '10x_chromium_5p': 'sc/sn RNA',
    '10x_flex': 'sc/sn RNA',
    '10x_multiome': 'sc/sn RNA',
    '10x_scrna': 'sc/sn RNA',
    '10x_snrna': 'sc/sn RNA',
    'smart-seq2': 'sc/sn RNA',
    'smart-seq3': 'sc/sn RNA',
    'cel-seq2': 'sc/sn RNA',
    'parse_evercode': 'sc/sn RNA',
    'bd_rhapsody': 'sc/sn RNA',
    'mars-seq': 'sc/sn RNA',
    'microwell-seq': 'sc/sn RNA',
    'drop-seq': 'sc/sn RNA',
    'snrna-seq': 'sc/sn RNA',
    'scrna-seq': 'sc/sn RNA',
    'snrna-seq (10x)': 'sc/sn RNA',
    'multiome': 'sc/sn RNA',
    # bulk
    'bulk_rna-seq': 'bulk RNA',
    'bulk': 'bulk RNA',
    # proteomics
    'mass-spectrometry': 'proteomics',
    'proteomics': 'proteomics',
    # spatial
    '10x_visium': 'spatial',
    '10x_xenium': 'spatial',
    'visium': 'spatial',
    'xenium': 'spatial',
    'merfish': 'spatial',
    'cosmx': 'spatial',
    'stereo-seq': 'spatial',
    'slide-seq': 'spatial',
    'slide-seqv2': 'spatial',
    'slide-tag': 'spatial',
    'slide-tags': 'spatial',
    'novast': 'spatial',
}


def _tech_class(technology) -> str:
    """Return a coarse top-level class for a technology value.

    Accepts a string, a list of strings, or None. If a list, the first
    class encountered is returned; when the list mixes classes 'mixed' is
    returned. Unknown technologies fall back to 'other'. Empty → ''.
    """
    if technology is None:
        return ''
    if isinstance(technology, list):
        seen: List[str] = []
        for value in technology:
            single = _tech_class(value)
            if single and single not in seen:
                seen.append(single)
        if not seen:
            return ''
        if len(seen) == 1:
            return seen[0]
        return 'mixed'
    text = str(technology).strip().lower()
    if not text:
        return ''
    return _TECH_CLASS_MAP.get(text, 'other')


# Organism display — small mono-letter chip. `Hs` for human, `Mm` for mouse,
# etc. Multi-organism datasets get one chip per organism. Colour scheme uses
# CSS classes (.org-chip.hs / .mm / …) defined in the templates.
_ORGANISM_CHIP: Dict[str, Dict[str, str]] = {
    'human':        {'abbrev': 'Hs', 'cls': 'hs'},
    'homo sapiens': {'abbrev': 'Hs', 'cls': 'hs'},
    'mouse':        {'abbrev': 'Mm', 'cls': 'mm'},
    'mus musculus': {'abbrev': 'Mm', 'cls': 'mm'},
    'rat':          {'abbrev': 'Rn', 'cls': 'rn'},
    'rattus norvegicus': {'abbrev': 'Rn', 'cls': 'rn'},
    'zebrafish':    {'abbrev': 'Dr', 'cls': 'dr'},
    'danio rerio':  {'abbrev': 'Dr', 'cls': 'dr'},
    'drosophila':   {'abbrev': 'Dm', 'cls': 'dm'},
    'drosophila melanogaster': {'abbrev': 'Dm', 'cls': 'dm'},
    'macaque':      {'abbrev': 'Mf', 'cls': 'mf'},
    'rhesus macaque': {'abbrev': 'Mf', 'cls': 'mf'},
    'macaca fascicularis': {'abbrev': 'Mf', 'cls': 'mf'},
    'c. elegans':   {'abbrev': 'Ce', 'cls': 'ce'},
    'caenorhabditis elegans': {'abbrev': 'Ce', 'cls': 'ce'},
}


def _organism_chips(organism) -> List[Dict[str, str]]:
    """Return a list of {abbrev, cls, full} chips for the organism field.

    Accepts a string or list. Unknown organisms get a passthrough chip with
    the raw value as abbrev and cls='other'. Multi-organism datasets return
    multiple chips, deduped in first-seen order.
    """
    if organism is None:
        return []
    if isinstance(organism, list):
        values: List = organism
    elif isinstance(organism, str):
        # Sometimes stored as "human | mouse" or "human, mouse"
        raw = organism.strip()
        if not raw:
            return []
        # Try common list delimiters first
        for sep in ('|', ','):
            if sep in raw:
                values = [v.strip() for v in raw.split(sep) if v.strip()]
                break
        else:
            values = [raw]
    else:
        return []
    out: List[Dict[str, str]] = []
    seen_abbrev: set = set()   # dedup by resulting abbrev (so 'human' and
                                # 'Homo sapiens' collapse to one Hs chip)
    for value in values:
        if not value:
            continue
        key = str(value).strip().lower()
        if not key:
            continue
        chip = _ORGANISM_CHIP.get(key)
        if chip:
            abbrev = chip['abbrev']
            cls = chip['cls']
        else:
            # Unknown — fall back to first 3 chars, class 'other'
            abbrev = str(value)[:3].strip() or '?'
            cls = 'other'
        if abbrev in seen_abbrev:
            continue
        seen_abbrev.add(abbrev)
        out.append({'abbrev': abbrev, 'cls': cls, 'full': str(value)})
    return out


# Cache the publication_status field parsed from data/h5adstore/<group>/index.md
# frontmatter. Loaded lazily on first read per group; each entry is either a
# string ('unpublished', 'published', …) or None (field absent). Cleared by
# calling ``_pub_status_cache.clear()`` if needed. Values are (mtime_ns, status)
# so the cache self-invalidates on file edits — same pattern as
# ``_paper_info_cache`` below.
_pub_status_cache: Dict[str, tuple] = {}

# Cache of paper_title / first_author / last_author parsed from index.md
# frontmatter, keyed by folder name. Value is (mtime_ns, info_dict) — mtime
# lets the cache self-invalidate when the .md is edited (via /admin/edit or a
# direct git pull), without cross-process coupling to ant-serve's PUT hook.
_paper_info_cache: Dict[str, tuple] = {}

# Sentinel values that mean "no paper metadata" for the three fields we care
# about. Case-insensitive.
_PAPER_EMPTY_SENTINELS = {'', 'na', 'n/a', 'none', 'null'}


def _paper_field_absent(value: Optional[str]) -> bool:
    """True when a paper-info field is missing / empty / a common placeholder."""
    if value is None:
        return True
    return str(value).strip().lower() in _PAPER_EMPTY_SENTINELS


def _paper_info_for_group(group_name: Optional[str]) -> Dict[str, str]:
    """Read ``paper_title`` / ``first_author`` / ``last_author`` from
    ``data/h5adstore/<group>/index.md`` frontmatter.

    Returns a dict with (possibly missing) keys ``paper_title``,
    ``first_author``, ``last_author`` — only fields that are present AND not
    an empty/na placeholder are included. Values are stripped strings with
    YAML soft-wrap continuation lines re-joined.

    Uses a tiny hand-rolled scanner (like ``_publication_status_for_group``)
    to avoid pulling in yaml on the landing hot path — but *does* support
    the folded-string continuation lines that longer paper titles are
    routinely wrapped across.
    """
    if not group_name:
        return {}
    path = _H5ADSTORE_ROOT / group_name / 'index.md'
    try:
        cur_mtime = path.stat().st_mtime_ns
    except OSError:
        cur_mtime = 0
    cached = _paper_info_cache.get(group_name)
    if cached and cached[0] == cur_mtime:
        return cached[1]
    result: Dict[str, str] = {}
    wanted = ('paper_title', 'first_author', 'last_author', 'journal')
    try:
        if path.is_file():
            with path.open('r', encoding='utf-8', errors='replace') as fh:
                in_fm = False
                lines: List[str] = []
                for lineno, line in enumerate(fh):
                    if line.startswith('---'):
                        if not in_fm:
                            in_fm = True
                            continue
                        break   # end of frontmatter
                    if in_fm:
                        lines.append(line.rstrip('\n'))
                    if lineno > 1000:   # bail on unreasonably long frontmatter
                        break
            # Walk through lines; when a top-level key we want appears,
            # gather its value plus any continuation lines (indented, not
            # a new key). Stop when a new top-level `key:` is seen.
            index = 0
            while index < len(lines):
                current = lines[index]
                stripped = current.lstrip()
                # Skip list items / continuation of a preceding non-wanted key
                if current and not current[0].isspace() and ':' in stripped:
                    key, _, first_value = stripped.partition(':')
                    key = key.strip().lower()
                    if key in wanted and key not in result:
                        chunks = [first_value.strip()]
                        cursor = index + 1
                        while cursor < len(lines):
                            follow = lines[cursor]
                            if not follow.strip():
                                break
                            # New top-level `key:` ends the value
                            if follow and not follow[0].isspace():
                                break
                            # Continuation line — indented text or list item.
                            # A list-of-authors under 'authors:' shouldn't
                            # reach us; we only look at first_author/last_author
                            # which are scalars, and paper_title which folds.
                            follow_stripped = follow.strip()
                            if follow_stripped.startswith('- '):
                                break   # actually a list — bail
                            chunks.append(follow_stripped)
                            cursor += 1
                        # Reassemble; strip surrounding quotes if any.
                        combined = ' '.join(c for c in chunks if c).strip()
                        if combined.startswith(("'", '"')) and combined.endswith(combined[0]):
                            combined = combined[1:-1].strip()
                        if not _paper_field_absent(combined):
                            result[key] = combined
                        index = cursor
                        continue
                index += 1
    except (OSError, UnicodeError):
        result = {}
    _paper_info_cache[group_name] = (cur_mtime, result)
    return result


def _publication_status_for_group(group_name: Optional[str]) -> Optional[str]:
    """Read ``publication_status`` from ``data/h5adstore/<group>/index.md``.

    ``group_name`` is the folder name (``collection.group`` from the API — the
    long-form like ``Blackburn2026``, NOT the short ``group_id``). Returns the
    frontmatter value (lower-cased) or None if the file/field is missing.
    """
    if not group_name:
        return None
    path = _H5ADSTORE_ROOT / group_name / 'index.md'
    try:
        cur_mtime = path.stat().st_mtime_ns
    except OSError:
        cur_mtime = 0
    cached = _pub_status_cache.get(group_name)
    if cached and cached[0] == cur_mtime:
        return cached[1]
    result: Optional[str] = None
    try:
        if path.is_file():
            # Minimal one-line YAML parse. The frontmatter is small and
            # well-formed; we only need one field. Avoids a yaml dep.
            with path.open('r', encoding='utf-8', errors='replace') as fh:
                in_fm = False
                for lineno, line in enumerate(fh):
                    if line.startswith('---'):
                        if not in_fm:
                            in_fm = True
                            continue
                        break   # end of frontmatter
                    if not in_fm:
                        continue
                    if line.lower().lstrip().startswith('publication_status:'):
                        _, _, value = line.partition(':')
                        result = value.strip().strip("'\"").lower() or None
                        break
                    if lineno > 500:   # frontmatter should be tiny
                        break
    except (OSError, UnicodeError):
        result = None
    _pub_status_cache[group_name] = (cur_mtime, result)
    return result


# ── canonical dataset date ──────────────────────────────────────────────────
# Preferred date shown next to a dataset row: the study's publication year
# when known (and NOT unpublished — otherwise we're claiming a fake publication
# date), else the file's on-disk mtime (upload date). Kept as a small helper so
# both landing + folder templates can render the same value.

import time as _time


def _dataset_date(dataset_info: Dict, group_name: Optional[str] = None,
                  publication_status: Optional[str] = None) -> Dict[str, Any]:
    """Return {iso, sort_ts} — the canonical date + a sortable epoch float.

    Rules (in order):
      1. ``year`` in the dataset .md AND publication_status != 'unpublished'
         → ISO date built from year/month/day (year alone → 'YYYY-01-01').
      2. otherwise → file mtime on disk (upload / last-modification date).
      3. neither available → empty iso, sort_ts = 0.
    """
    pub = (publication_status or '').lower()
    year = dataset_info.get('year')
    # normalize year: API sometimes hands it back as a string
    if isinstance(year, str) and year.isdigit():
        year_int: Optional[int] = int(year)
    elif isinstance(year, int):
        year_int = year
    else:
        year_int = None
    if year_int and pub != 'unpublished':
        month = dataset_info.get('month') or 1
        day = dataset_info.get('day') or 1
        try:
            month = int(month); day = int(day)
        except (TypeError, ValueError):
            month, day = 1, 1
        iso = f'{year_int:04d}-{month:02d}-{day:02d}'
        try:
            ts = _time.mktime((year_int, month, day, 0, 0, 0, 0, 0, -1))
        except (OverflowError, ValueError):
            ts = 0.0
        return {'iso': iso, 'sort_ts': ts}

    # Fall back to on-disk mtime of the .duckdb (best proxy for "upload").
    path_str = dataset_info.get('path') or ''
    if path_str and group_name is not None:
        for candidate in (
            _H5ADSTORE_ROOT / path_str,
            _H5ADSTORE_ROOT / group_name / Path(path_str).name,
        ):
            try:
                if candidate.is_file():
                    mtime = candidate.stat().st_mtime
                    iso = _time.strftime('%Y-%m-%d', _time.localtime(mtime))
                    return {'iso': iso, 'sort_ts': mtime}
            except OSError:
                continue
    return {'iso': '', 'sort_ts': 0.0}


# ── brain-region tree sort ──────────────────────────────────────────────────
# Order tissues by their DFS position in the anthive ontology hierarchy
# (lib/_ontology_hierarchy.yaml). CSF + spinal cord sink to the bottom; anything
# not in the hierarchy sorts alphabetically after everything else. Multi-region
# datasets use their FIRST tissue's DFS position as the sort key.
_ONTOLOGY_PATH = Path(__file__).parent.parent / 'lib' / '_ontology_hierarchy.yaml'


def _load_tissue_hierarchy() -> Dict[str, Optional[str]]:
    """Parse the tissue: block out of ``_ontology_hierarchy.yaml``.

    Minimal parser (no PyYAML in the web scope): reads ``child: parent`` under
    the ``tissue:`` heading. Blank / comment / non-key lines are skipped.
    Returns ``{}`` when the file is absent.
    """
    out: Dict[str, Optional[str]] = {}
    try:
        if not _ONTOLOGY_PATH.is_file():
            return out
        with _ONTOLOGY_PATH.open('r', encoding='utf-8', errors='replace') as fh:
            section: Optional[str] = None
            for line in fh:
                # strip trailing comment
                comment_idx = line.find('#')
                if comment_idx >= 0:
                    line = line[:comment_idx]
                stripped = line.rstrip('\n')
                if not stripped.strip():
                    continue
                # top-level key: no indent, ends in ':'
                if not stripped.startswith(' ') and not stripped.startswith('\t'):
                    key = stripped.rstrip().rstrip(':').strip()
                    section = key if key in ('tissue', 'disease') else None
                    continue
                if section != 'tissue':
                    continue
                # child: parent line under `tissue:`
                content = stripped.strip()
                if ':' not in content:
                    continue
                child, _, parent = content.partition(':')
                child = child.strip().strip('"').strip("'")
                parent = parent.strip().strip('"').strip("'")
                if not child:
                    continue
                out[child.lower()] = parent.lower() if parent and parent.lower() != 'null' else None
    except (OSError, UnicodeError):
        return {}
    return out


# Bottom-drawer tissues (sink to the end but before "unknown"). Lower-case.
_TISSUE_TAIL = ('spinal cord', 'csf')


def _build_tissue_dfs_order() -> Dict[str, int]:
    """Compute a DFS ordering of the tissue hierarchy: {lower(term): rank}.

    Roots are visited in a stable order (brain first, other CNS/organs next,
    tail terms last). Children walked alphabetically for reproducibility.
    Unknown tissues get rank = LARGE_INT so they sort after everything.
    """
    hierarchy = _load_tissue_hierarchy()
    if not hierarchy:
        return {}
    # build parent → children map
    children: Dict[Optional[str], List[str]] = defaultdict(list)
    for child, parent in hierarchy.items():
        children[parent].append(child)
    for lst in children.values():
        lst.sort()   # deterministic
    order: Dict[str, int] = {}
    counter = [0]

    def visit(node: str) -> None:
        if node in order:
            return
        order[node] = counter[0]
        counter[0] += 1
        for child in children.get(node, ()):
            visit(child)

    # Roots (parent == None). Put 'brain' first (the vast majority of the
    # catalog is brain), then the rest alphabetically, tail terms last.
    roots = [r for r in children.get(None, []) if r not in _TISSUE_TAIL]
    if 'brain' in roots:
        roots.remove('brain')
        roots = ['brain'] + sorted(roots)
    else:
        roots = sorted(roots)
    for root in roots:
        visit(root)
    for tail in _TISSUE_TAIL:
        if tail in hierarchy:
            visit(tail)
    return order


_TISSUE_DFS_ORDER: Dict[str, int] = _build_tissue_dfs_order()
_TISSUE_UNKNOWN_RANK = 10_000_000   # sinks unknowns; alpha-sort applied after


def _tissue_sort_key(tissues) -> int:
    """Rank for the first tissue of a dataset by its DFS position in the
    ontology hierarchy. Unknown / missing → ``_TISSUE_UNKNOWN_RANK`` (so they
    sort after every known term; caller adds a secondary alpha sort)."""
    if not tissues:
        return _TISSUE_UNKNOWN_RANK
    first = tissues[0] if isinstance(tissues, list) else tissues
    if not first:
        return _TISSUE_UNKNOWN_RANK
    return _TISSUE_DFS_ORDER.get(str(first).lower(), _TISSUE_UNKNOWN_RANK)


def _tissue_descendants(node: str,
                        hierarchy: Optional[Dict[str, Optional[str]]] = None
                        ) -> set:
    """Return all transitive descendants of ``node`` in the tissue hierarchy
    (child → parent) — the set does NOT include ``node`` itself. Matching is
    case-insensitive on the ontology labels; the returned strings are the
    lower-cased ontology forms."""
    if hierarchy is None:
        hierarchy = _load_tissue_hierarchy()
    if not hierarchy:
        return set()
    target = str(node).lower()
    children: Dict[str, List[str]] = defaultdict(list)
    for child, parent in hierarchy.items():
        if parent:
            children[parent].append(child)
    out: set = set()
    stack = list(children.get(target, ()))
    while stack:
        term = stack.pop()
        if term in out:
            continue
        out.add(term)
        stack.extend(children.get(term, ()))
    return out


def build_tissue_tree(collections: List[Dict]) -> List[Dict]:
    """Return the tissue ontology as a nested tree annotated with per-node
    collection counts.

    Shape::

        [{"name": "brain", "count": 156, "children": [
            {"name": "forebrain", "count": 120, "children": [
                {"name": "cortex", "count": 89, "children": [
                    {"name": "dorsolateral prefrontal cortex", "count": 42,
                     "children": []},
                    ...
                ]}, ...
            ]}, ...
        ]},
         {"name": "tumor", "count": 1, "children": []},
         ...]

    ``count`` is the aggregate number of collections whose (any) tissue value
    falls under that subtree — including the node itself when a collection is
    labelled with the parent term. Collections with tissue values that aren't
    in the hierarchy at all get added as extra ROOT leaves (so a novel
    catalogue term is still filterable). The name field preserves the
    ontology's original casing (as read from the YAML), so the client can
    render user-facing labels; matching against ``data-tissue`` attributes on
    the client is case-insensitive.
    """
    hierarchy = _load_tissue_hierarchy()   # lower-case → lower-case | None
    # Build children map keyed by lower-case names.
    children_lc: Dict[Optional[str], List[str]] = defaultdict(list)
    for child, parent in hierarchy.items():
        children_lc[parent].append(child)
    for lst in children_lc.values():
        lst.sort()

    # Load the original casing of every ontology term (so the UI shows
    # "Brodmann (1909) area 17" rather than a lower-cased version).
    display_name: Dict[str, str] = _load_tissue_display_names()

    # Direct-hit collection counts keyed by lower-case tissue value.
    direct_lc: Dict[str, int] = defaultdict(int)
    catalog_lc_terms: set = set()
    for c in collections:
        full = (c.get('tissue') or {}).get('full') or ''
        if not full:
            continue
        vals = {v.strip().lower() for v in full.split(',') if v.strip()}
        for v in vals:
            direct_lc[v] += 1
            catalog_lc_terms.add(v)

    # Descendants map (lower-case → set of lower-case descendant terms).
    descendants_lc: Dict[str, set] = {}
    for term in hierarchy:
        descendants_lc[term] = _tissue_descendants(term, hierarchy)

    def subtree_count(term_lc: str) -> int:
        """Number of DISTINCT collections whose tissue is term or any descendant."""
        matched: set = set()
        subtree_terms = {term_lc} | descendants_lc.get(term_lc, set())
        for idx, c in enumerate(collections):
            full = (c.get('tissue') or {}).get('full') or ''
            if not full:
                continue
            vals = {v.strip().lower() for v in full.split(',') if v.strip()}
            if vals & subtree_terms:
                matched.add(idx)
        return len(matched)

    def render(term_lc: str) -> Dict:
        kids_lc = children_lc.get(term_lc, [])
        kids = [render(k) for k in kids_lc]
        return {
            'name': display_name.get(term_lc, term_lc),
            'name_lc': term_lc,
            'count': subtree_count(term_lc),
            'children': kids,
        }

    # Roots — same ordering the sort uses: brain first, other CNS/organs
    # alphabetically, tail terms (spinal cord, csf) last.
    roots_hier = [r for r in children_lc.get(None, []) if r not in _TISSUE_TAIL]
    if 'brain' in roots_hier:
        roots_hier.remove('brain')
        roots_hier = ['brain'] + sorted(roots_hier)
    else:
        roots_hier = sorted(roots_hier)
    tail_roots = [t for t in _TISSUE_TAIL if t in hierarchy]

    tree: List[Dict] = []
    for r in roots_hier + tail_roots:
        tree.append(render(r))

    # Orphan catalog terms not covered by the hierarchy — render as root leaves
    # so novel values still filter.
    hierarchy_lc = set(hierarchy.keys())
    orphans = sorted(catalog_lc_terms - hierarchy_lc)
    for orphan in orphans:
        tree.append({
            'name': orphan,
            'name_lc': orphan,
            'count': direct_lc.get(orphan, 0),
            'children': [],
        })
    return tree


def _load_tissue_display_names() -> Dict[str, str]:
    """Return {lower(term): original_casing_term} for every tissue label in
    the ontology YAML. Uses the same minimal parser as
    ``_load_tissue_hierarchy`` so we don't depend on PyYAML."""
    out: Dict[str, str] = {}
    try:
        if not _ONTOLOGY_PATH.is_file():
            return out
        with _ONTOLOGY_PATH.open('r', encoding='utf-8', errors='replace') as fh:
            section: Optional[str] = None
            for line in fh:
                comment_idx = line.find('#')
                if comment_idx >= 0:
                    line = line[:comment_idx]
                stripped = line.rstrip('\n')
                if not stripped.strip():
                    continue
                if not stripped.startswith(' ') and not stripped.startswith('\t'):
                    key = stripped.rstrip().rstrip(':').strip()
                    section = key if key in ('tissue', 'disease') else None
                    continue
                if section != 'tissue':
                    continue
                content = stripped.strip()
                if ':' not in content:
                    continue
                child, _, _parent = content.partition(':')
                child = child.strip().strip('"').strip("'")
                if not child:
                    continue
                out[child.lower()] = child
    except (OSError, UnicodeError):
        return {}
    return out


def _build_tissue_ancestors() -> Dict[str, List[str]]:
    """Return ``{term: [ancestor, …]}`` for every tissue in the ontology.

    The ancestor list runs from the immediate parent up to the root (exclusive
    of the term itself), in bottom-up order.  Terms are stored in their
    original (mixed-case) form from the YAML.  Lower-case matching is the
    caller's responsibility.

    Returns:
        Dict mapping each ontology label to its ordered ancestor list.
        Root terms map to ``[]``.
    """
    hierarchy = _load_tissue_hierarchy()   # lower-case child → lower-case parent | None
    display = _load_tissue_display_names()  # lower-case → original casing

    def display_of(term_lc: str) -> str:
        return display.get(term_lc, term_lc)

    out: Dict[str, List[str]] = {}
    for term_lc in hierarchy:
        ancestors: List[str] = []
        current = hierarchy[term_lc]
        while current is not None:
            ancestors.append(display_of(current))
            current = hierarchy.get(current)
        out[display_of(term_lc)] = ancestors
    return out


# Module-level cache: {display_term: [ancestor_display, ...]}
_TISSUE_ANCESTORS: Dict[str, List[str]] = _build_tissue_ancestors()


def _short_count(n: Optional[int]) -> str:
    """Humanize a cell-count: 999, 1.4k, 144k, 2.3M."""
    if not n:
        return '—'
    if n < 1_000:
        return f'{n}'
    if n < 100_000:
        return f'{n/1_000:.1f}k'
    if n < 1_000_000:
        return f'{int(round(n/1_000))}k'
    return f'{n/1_000_000:.1f}M'


def _filesize(n: Optional[int]) -> str:
    """Humanise a byte count for download listings: 1.2 KB, 340 MB, 4.1 GB."""
    if n is None:
        return ''
    if n < 1024:
        return f'{n} B'
    size = float(n)
    for unit in ('KB', 'MB', 'GB', 'TB'):
        size /= 1024
        if size < 1024 or unit == 'TB':
            return f'{size:.1f} {unit}' if size < 100 else f'{size:.0f} {unit}'
    return f'{size:.0f} TB'


# Register Jinja2 helpers — templates use {{ value|short_count }} / {{ format_count(n) }}
templates.env.filters['short_count'] = _short_count
templates.env.filters['filesize'] = _filesize
templates.env.globals['format_count'] = _short_count


def _summarize_meta_field(
    dbs: List[Dict],
    field: str,
    abbrev_map: Optional[Dict] = None,
    max_len: Optional[int] = None,
) -> Dict[str, str]:
    """Return {'abbrev': ..., 'full': ...} summarising a metadata field across datasets.

    Single unique value → abbreviated form + full value as tooltip.
    Multiple unique values → 'mix' + all values listed as tooltip.
    All null → empty strings (caller is expected to hide the cell/pill).
    """
    raw_values = [db.get(field) for db in dbs]
    flat: List[str] = []
    for raw_value in raw_values:
        if isinstance(raw_value, list):
            flat.extend(str(v) for v in raw_value if v)
        elif raw_value:
            flat.append(str(raw_value))

    unique = sorted(set(flat))

    if not unique:
        return {'abbrev': '', 'full': ''}

    if len(unique) == 1:
        full_value = unique[0]
        if abbrev_map:
            abbrev = abbrev_map.get(full_value.lower(), full_value[:6])
        elif max_len and len(full_value) > max_len:
            abbrev = full_value[:max_len] + '…'
        else:
            abbrev = full_value
        return {'abbrev': abbrev, 'full': full_value}

    return {'abbrev': 'mix', 'full': ', '.join(unique)}


# ── data builders ──────────────────────────────────────────────────────────────

def _all_databases(api_url: str) -> List[Dict]:
    """All databases the visitor sees, from the API; fetched once per page request.

    Each call gets its own list of shallow dict copies, so a caller that adds a key to a dataset
    does not change what the next caller of the same request reads.
    """
    memo = _REQUEST_DATABASES.get()
    if memo is None:
        return _api_get(api_url, '/databases').get('databases', [])
    if api_url not in memo:
        memo[api_url] = _api_get(api_url, '/databases').get('databases', [])
    return [dict(db) if isinstance(db, dict) else db for db in memo[api_url]]


def _modified_ts(db: Dict) -> str:
    """Best-available modification timestamp for a single dataset.

    Order of preference:
      1. mus `updated` (auto-stamped ISO 8601 on every metadata change)
      2. mus `created`
      3. .md `date` (manually set ISO date)
      4. .md `year` cast to ISO ('2026' → '2026-01-01')
      5. empty string

    Returned as an ISO-ish string so lexical sort works as chronological.
    """
    for key in ('updated', 'created', 'date'):
        v = db.get(key)
        if v:
            return str(v)
    y = db.get('year')
    if y:
        return f'{y}-01-01'
    return ''


# Level severity ordering — higher wins the "highest level" reduce on a group.
_CAVEAT_LEVEL_RANK: Dict[str, int] = {'low': 1, 'medium': 2, 'high': 3}


def _summarize_caveats(caveats: Optional[List[Dict]]) -> Dict[str, Any]:
    """Reduce a caveat list to (n, max_level) for group-index badges.

    Unknown/missing levels are treated as 'low' so a badly-formed entry never
    silently disappears from the count but also doesn't spuriously escalate.
    Returns ``{'n': 0, 'max_level': None}`` when there are no caveats.
    """
    if not caveats:
        return {'n': 0, 'max_level': None}
    max_rank = 0
    max_level: Optional[str] = None
    for c in caveats:
        lvl = (c.get('level') if isinstance(c, dict) else None) or 'low'
        rank = _CAVEAT_LEVEL_RANK.get(lvl, 1)
        if rank > max_rank:
            max_rank = rank
            max_level = lvl
    return {'n': len(caveats), 'max_level': max_level or 'low'}


# ── landing-page list helpers ─────────────────────────────────────────────────
# The catalogue list shows plain words and only the values that set a
# collection apart from the rest of the catalogue; these maps turn ontology
# terms and technology classes into readable labels.
_CELLTYPE_PLAIN = {
    'microglial cell': 'microglia', 'microglia': 'microglia',
    'astrocyte': 'astrocytes', 'oligodendrocyte': 'oligodendrocytes',
    'oligodendrocyte precursor cell': 'OPCs', 'neuron': 'neurons',
    'excitatory neuron': 'excitatory neurons', 'inhibitory neuron': 'inhibitory neurons',
    'myeloid cell': 'myeloid cells', 'macrophage': 'macrophages',
    'endothelial cell': 'endothelial cells', 'pericyte': 'pericytes', 'pericyte cell': 'pericytes',
    'vascular associated smooth muscle cell': 'smooth muscle cells',
}
_TISSUE_PLAIN = {
    'brodmann (1909) area 17': 'visual cortex (BA17)',
}
# Disease values that describe controls rather than a condition: never tags.
_CONTROL_VALUES = {'normal', 'control', 'healthy', 'none', 'not applicable'}
_TAG_GROUP_WORD = {'organism': 'species', 'method': 'methods', 'tissue': 'regions',
                   'celltype': 'cell types', 'disease': 'conditions'}
# Dataset status facets of the collection list (doc/DESIGN_dataset_status.md): never tags, filter chips only.
# `tier` (access tier, values public / internal / private, URL `tier=`) replaced `visibility` (URL `vis=`) in
# 2.54.0; old `vis=` links are mapped in index.html (public to public, private to internal and private).
STATUS_FACETS = ('tier', 'agreement', 'owner')
_STATUS_FACET_KEYS = {'tier': 'tier', 'agreement': 'agreement_label', 'owner': 'owner_label'}
_TECH_PLAIN = {
    'sc/sn RNA': 'single-cell RNA', 'bulk RNA': 'bulk RNA', 'spatial': 'spatial',
    'proteomics': 'proteomics', 'other': 'other method',
}
_FACET_SKIP = {'', 'na', 'n/a', 'none', 'null', 'unknown', 'mixed', 'mix', 'other'}
LANDING_FACETS = ('organism', 'celltype', 'tissue', 'method', 'disease') + STATUS_FACETS


def _fold_text(text: str) -> str:
    """Lower-case, accent-free, whitespace-collapsed text for client search."""
    decomposed = unicodedata.normalize('NFKD', str(text or ''))
    stripped = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(stripped.lower().split())


def _plain_facet_value(field: str, value: str) -> str:
    text = str(value).strip()
    if field == 'celltype':
        return _CELLTYPE_PLAIN.get(text.lower(), text)
    if field == 'method':
        return _TECH_PLAIN.get(text, text)
    if field == 'tissue':
        return _TISSUE_PLAIN.get(text.lower(), text)
    return text


def _collection_facets(dbs: List[Dict]) -> Dict[str, List[str]]:
    """Plain-word facet values per field, unioned over a collection's datasets."""
    out: Dict[str, List[str]] = {}
    statuses = [dataset_status(db) for db in dbs]
    for field in STATUS_FACETS:
        key = _STATUS_FACET_KEYS[field]
        if field == 'tier':
            present = {status['tier'] for status in statuses}
            out[field] = [tier for tier in ACCESS_TIERS if tier in present]
            continue
        out[field] = sorted({status[key] or STATUS_NOT_SET for status in statuses},
                            key=lambda value: (value == STATUS_NOT_SET, value.lower()))
    for field in LANDING_FACETS:
        if field in STATUS_FACETS:
            continue
        values: List[str] = []
        for db in dbs:
            if field == 'method':
                raw = [_tech_class(t) for t in _as_list(db.get('technology'))]
            else:
                source_field = 'celltype' if field == 'celltype' else field
                raw = _as_list(db.get(source_field)) or (
                    _as_list(db.get('cell_type')) if field == 'celltype' else [])
            for item in raw:
                # disease names contain commas ('leukoencephalopathy, diffuse hereditary, with spheroids 1')
                for part in ([str(item)] if field == 'disease' else str(item).split(',')):
                    if part.strip().lower() in _FACET_SKIP:
                        continue
                    plain = _plain_facet_value(field, part)
                    if plain and plain not in values:
                        values.append(plain)
        out[field] = sorted(values, key=str.lower)
    return out


_ADDED_PLACEHOLDER = re.compile(r'^\d{4}-01-01$')


def _collection_added(collection_meta: Dict, last_modified: str) -> str:
    """Date a collection was added: index.md date unless it is a YYYY-01-01
    placeholder, then the newest dataset modification date."""
    curated = str(collection_meta.get('date') or '').strip()[:10]
    if curated and not _ADDED_PLACEHOLDER.match(curated):
        return curated
    return str(last_modified or '')[:10]


def _collection_search_text(name: str, group_id: str, paper: Dict, collection_meta: Dict,
                            facets: Dict[str, List[str]], dbs: List[Dict]) -> str:
    """Everything a person might type to find a collection, folded for search."""
    parts: List[str] = [name, group_id, collection_meta.get('group') or '',
                        collection_meta.get('title') or '', collection_meta.get('summary') or '',
                        (collection_meta.get('description') or '')[:1500],
                        str(collection_meta.get('year') or ''), str(collection_meta.get('doi') or ''),
                        str(collection_meta.get('pmid') or ''), str(collection_meta.get('accession') or '')]
    parts += [paper.get(k) or '' for k in ('paper_title', 'first_author', 'last_author', 'journal')]
    for values in facets.values():
        parts += values
    for db in dbs:
        for key in ('id', 'file_id', 'basename', 'title', 'description', 'organism', 'tissue',
                    'celltype', 'cell_type', 'disease', 'condition', 'region', 'technology',
                    'suspension_type', 'experimental_system', 'accession', 'doi', 'pmid',
                    'contributor', 'access', 'source', 'year', 'agreement', 'agreement_ref', 'owner'):
            parts += [str(v) for v in _as_list(db.get(key))]
        status = dataset_status(db)
        parts += [status['visibility'], status['tier'], status['agreement_label'], status['owner_label']]
        parts.append((db.get('markdown') or '')[:600])
    return _fold_text(' '.join(p for p in parts if p))


def _landing_tags(facets: Dict[str, List[str]], defaults: Dict[str, set]) -> List[Dict[str, str]]:
    """Facet values that differ from the catalogue default, organism and method
    first. More than two unusual values in one field collapse into a single
    count tag ("11 regions") whose title lists them."""
    tags: List[Dict[str, str]] = []
    for field in ('organism', 'method', 'tissue', 'celltype', 'disease'):
        unusual = [v for v in facets.get(field) or []
                   if v not in defaults.get(field, set())
                   and not (field == 'disease' and v.lower() in _CONTROL_VALUES)]
        if len(unusual) > 2:
            tags.append({'field': field, 'value': f"{len(unusual)} {_TAG_GROUP_WORD[field]}",
                         'title': ', '.join(unusual)})
        else:
            tags += [{'field': field, 'value': v, 'title': v} for v in unusual]
    return tags


def _collection_access_label(access_values: List[str]) -> str:
    """One visibility word per collection: 'public', 'private', or 'partly public'
    when datasets disagree. Takes stored access values ('internal' reads 'private')
    or visibility words."""
    values = sorted({visibility_word(value) for value in (access_values or ['internal'])})
    if len(values) == 1:
        return values[0]
    return 'partly public'


def landing_access_marks(collections: List[Dict]) -> str:
    """Set coll['access_mark'] only where a collection's access differs from
    the catalogue majority, so the mark carries information. Returns the
    majority label. Majority non-public: public ones get a muted 'public'
    mark. Majority public: non-public ones get the lock."""
    counts: Dict[str, int] = defaultdict(int)
    for coll in collections:
        coll['access_label'] = _collection_access_label(coll.get('visibility_values') or coll.get('access_values') or [])
        counts[coll['access_label']] += 1
    majority = max(counts.items(), key=lambda item: (item[1], item[0]))[0] if counts else 'private'
    for coll in collections:
        label = coll['access_label']
        if label == majority:
            coll['access_mark'] = None
        elif label == 'public' or (majority != 'public' and label == 'partly public'):
            coll['access_mark'] = {'kind': 'public', 'text': label,
                                   'title': "Public collection, may be shared outside the lab"
                                            if label == 'public' else
                                            "Some datasets are public, others private"}
        else:
            coll['access_mark'] = {'kind': 'lock', 'text': label,
                                   'title': "Private collection, for the people who sign in to this site. "
                                            "Do not pass the data on."}
    return majority


def landing_facet_defaults(collections: List[Dict], share: float = 0.30) -> Dict[str, set]:
    """Per facet, the single most common value when at least `share` of all
    collections carry it: the catalogue's unstated default, not shown as a tag."""
    total = len(collections) or 1
    defaults: Dict[str, set] = {}
    for field in LANDING_FACETS:
        counts: Dict[str, int] = defaultdict(int)
        for coll in collections:
            for value in (coll.get('facets') or {}).get(field) or []:
                counts[value] += 1
        top = max(counts.items(), key=lambda item: (item[1], item[0]), default=None)
        defaults[field] = {top[0]} if top and top[1] / total >= share else set()
    return defaults


def _authors_label(first: Optional[str], last: Optional[str]) -> str:
    """'First … Last' for the landing list, or whichever name is known."""
    first, last = (first or '').strip(), (last or '').strip()
    if first and last and first != last:
        return f"{first} … {last}"
    return first or last


def _cells_label(count: Optional[int]) -> str:
    """Readable cell count: '88 cells', '3.9 k cells', '833 k cells', '1.4 M cells'."""
    if not count:
        return ''
    if count < 1000:
        return f"{count} cells"
    if count < 10_000:
        return f"{count / 1000:.1f} k cells"
    if count < 1_000_000:
        return f"{round(count / 1000)} k cells"
    return f"{count / 1_000_000:.1f} M cells"


def get_collection_list(api_url: str) -> List[Dict]:
    """Build collection list by grouping API databases by group_id."""
    databases = _all_databases(api_url)

    groups: Dict[str, List[Dict]] = defaultdict(list)
    for db in databases:
        groups[db.get('group_id') or db['id'].split('/')[0]].append(db)

    collections = []
    for group_id, dbs in groups.items():
        total_cells = sum(db.get('n_cells') or 0 for db in dbs)
        collection_meta = (dbs[0].get('collection') or {})
        # Display name falls through: index.md `title` (curator override) →
        # `group` (folder name) → `group_id`. Blank/whitespace title is
        # ignored so a cleared field reverts to the folder name.
        name = (
            (collection_meta.get('title') or '').strip()
            or collection_meta.get('group')
            or group_id
        )
        # Group modification = most recent member modification.
        last_modified = max((_modified_ts(db) for db in dbs), default='')

        # publication_status is a collection-level attribute (index.md
        # frontmatter). Ant-serve doesn't expose it yet; read from disk.
        pub_status = _publication_status_for_group(collection_meta.get('group'))
        # paper_title / first_author / last_author likewise come straight from
        # the folder's index.md frontmatter — the /databases endpoint doesn't
        # expose them. Landing renders them on the collection row's line 1.
        paper_info = _paper_info_for_group(collection_meta.get('group'))
        facets = _collection_facets(dbs)

        # Unified source+publication icon (one glyph per collection). The
        # shape is semantically about *provenance* — beaker = lab-generated
        # (source=internal), globe = imported from an external source. That
        # matches how users read the icon on a collection card ("is this
        # ours?"). We deliberately use `source` here, not `access`: a
        # collection where every dataset was lab-generated but a subset is
        # currently public-shareable ('access=public') is still lab-
        # generated. Per-dataset icons on the folder page keep using
        # `access` (a per-dataset shareability concern).
        #
        # Aggregation: if any dataset was imported (source=external) we show
        # the globe — a "mixed" collection with even one imported dataset is
        # not wholly lab-generated. Missing source defaults to 'internal'
        # (matches the safer-default contract elsewhere).
        source_values = sorted({(db.get('source') or 'internal').lower() for db in dbs})
        # Map source vocabulary → the access glyph vocabulary that
        # _access_pub_icon speaks (internal → beaker, public → globe).
        coll_is_external = any(v not in ('internal',) for v in source_values)
        icon_access = 'public' if coll_is_external else 'internal'
        pub_icon = _access_pub_icon(icon_access, pub_status)
        # Rewrite the icon labels to source-terminology so the tooltip
        # reads correctly (the shape encodes provenance here, not
        # shareability). Keep the publication_status half untouched.
        source_word = 'imported' if coll_is_external else 'lab-generated'
        pub_icon = {
            **pub_icon,
            'access': source_word,
            'tooltip': f"{source_word} · {pub_icon['publication']}",
        }

        # Canonical dataset date: for the collection use the newest date
        # across its datasets (published year OR most-recent mtime).
        member_dates = [
            _dataset_date(db, group_name=collection_meta.get('group'),
                          publication_status=pub_status)
            for db in dbs
        ]
        best = max(member_dates, key=lambda d: d['sort_ts']) if member_dates else {'iso': '', 'sort_ts': 0.0}
        dataset_date = {'iso': best['iso'], 'sort_ts': best['sort_ts']}

        collections.append({
            'name': name,
            'group_id': group_id,
            'browse_id': group_id,
            'dataset_count': len(dbs),
            'total_cells': total_cells or None,
            # all API-registered databases have a duckdb (local or S3)
            'all_converted': True,
            'some_converted': True,
            'duckdb_count': len(dbs),
            'update_pending': 0,
            'last_modified': last_modified,
            'publication_status': pub_status,
            'pub_icon': pub_icon,
            'dataset_date': dataset_date,
            'paper_title': paper_info.get('paper_title') or '',
            'first_author': paper_info.get('first_author') or '',
            'last_author': paper_info.get('last_author') or '',
            # Sort key for a per-collection tissue-hierarchy sort — highest =
            # sinks to the bottom. Multi-region collections use the first
            # dataset's first tissue.
            'tissue_rank': _tissue_sort_key([db.get('tissue') for db in dbs if db.get('tissue')]),
            'description': None,
            # one-line collection summary (index.md frontmatter `description`,
            # exposed by the API as collection.summary — distinct from
            # collection.description which is the index.md body). Shown on the
            # landing page under the collection name.
            'summary': collection_meta.get('summary'),
            # Group-level summaries: single shared value → that value;
            # multiple values across datasets → "mix". Used by index.html.
            'organism':        _summarize_meta_field(dbs, 'organism',        abbrev_map=_ORGANISM_ABBREV),
            'technology':      _summarize_meta_field(dbs, 'technology',      abbrev_map=_TECHNOLOGY_ABBREV),
            'technology_category': _summarize_meta_field(dbs, 'technology_category', max_len=12),
            'celltype':        _summarize_meta_field(dbs, 'celltype',        abbrev_map=_CELLTYPE_ABBREV),
            'suspension_type': _summarize_meta_field(dbs, 'suspension_type', abbrev_map=_SUSPENSION_ABBREV),
            'tissue':          _summarize_meta_field(dbs, 'tissue',          abbrev_map=_TISSUE_ABBREV),
            'disease':         _summarize_meta_field(dbs, 'disease',         abbrev_map=_DISEASE_ABBREV),
            'source':          _summarize_meta_field(dbs, 'source',          abbrev_map=_SOURCE_ABBREV),
            'access':          _summarize_meta_field(dbs, 'access',          abbrev_map=_ACCESS_ABBREV),
            # Per-organism chips — one letter chip per organism (Hs, Mm, …),
            # so a multi-species collection ("human | mouse") gets two chips
            # side by side instead of a "mix" placeholder.
            'organism_chips': _organism_chips(sorted({
                item.strip().lower()
                for db in dbs
                for item in _as_list(db.get('organism'))
                if item and str(item).strip()
            } - {''})),
            # Top-level tech classification (sc/sn RNA, bulk RNA, spatial, …).
            # Multi-tech collections resolve to 'mixed'.
            'tech_class': _tech_class(sorted({
                str(item).strip().lower()
                for db in dbs
                for item in _as_list(db.get('technology'))
                if item and str(item).strip()
            } - {''})),
            # any member dataset with is_secondary=true → mark the whole
            # collection as containing secondary data. All-primary stays False.
            'has_secondary': any(bool(db.get('is_secondary')) for db in dbs),
            # Landing list: plain-word facets, paper line extras, sort keys
            # and the folded search text the client-side filter reads.
            'facets': facets,
            'journal': paper_info.get('journal') or '',
            'paper_year': str(collection_meta.get('year') or ''),
            'added': _collection_added(collection_meta, last_modified),
            'non_public': any(dataset_visibility(db) != 'public' for db in dbs),
            'access_values': sorted({str(db.get('access') or 'internal').lower() for db in dbs}),
            'visibility_values': sorted({dataset_visibility(db) for db in dbs}),
            'status': collection_status(dbs),
            'search_text': _collection_search_text(name, group_id, paper_info, collection_meta, facets, dbs),
        })

    # Default sort: newest-first by last_modified (empty values sink to the
    # bottom). Lexical compare works because all timestamps are ISO-ish.
    collections.sort(key=lambda c: (c['last_modified'] or '', c['name']), reverse=True)
    return collections


def get_filter_options(collections: List[Dict]) -> Dict[str, List[str]]:
    """Compute the unique 'full' values across all collections for each filter
    field. Used to populate the frontpage dropdowns.

    A folder with multiple values in a field contributes each of them
    (e.g. organism='human, mouse' → ['human', 'mouse']).
    """
    fields = ['organism', 'technology_category', 'technology', 'celltype',
              'suspension_type', 'tissue', 'disease', 'source', 'access']
    out: Dict[str, set] = {f: set() for f in fields}
    for c in collections:
        for f in fields:
            full = (c.get(f) or {}).get('full') or ''
            if not full:
                continue
            for value in full.split(','):
                value = value.strip()
                if value:
                    out[f].add(value)
    return {f: sorted(out[f]) for f in fields}


def get_collection_datasets(api_url: str, group_id: str) -> tuple:
    """Return (datasets, description_html, collection_meta) for a collection.

    ``collection_meta`` splits the per-dataset metadata fields into those that
    are *constant* across every dataset in the collection (hoisted to inert
    header pills, and dropped from the table) vs those that *vary* (kept as
    table columns). So the dataset table only shows the discriminating fields —
    e.g. an all-microglia collection shows one 'microglial cell' pill in the
    header instead of repeating it down a Cell column.
    """
    databases = _all_databases(api_url)

    datasets = []
    description_html = None
    group_dbs = []

    # publication_status is collection-level (index.md frontmatter).
    # Read it once — we need it for the icon + canonical date on every row.
    pub_status: Optional[str] = None
    group_folder: Optional[str] = None
    for db in databases:
        if (db.get('group_id') or db['id'].split('/')[0]) == group_id:
            group_folder = (db.get('collection') or {}).get('group')
            break
    pub_status = _publication_status_for_group(group_folder)

    for db in databases:
        if (db.get('group_id') or db['id'].split('/')[0]) != group_id:
            continue
        group_dbs.append(db)

        if description_html is None:
            # Collection blurb = the markdown body of the collection's top-level
            # index.md (REST API 2.5 `collection.description`). NOT `experiment`,
            # which is a per-dataset field that read confusingly as the blurb.
            body = ((db.get('collection') or {}).get('description') or '').strip()
            # The index.md body conventionally opens with `# <Group>` — drop that
            # leading H1 so it doesn't duplicate the page title rendered above.
            lines = body.split('\n')
            if lines and lines[0].lstrip().startswith('# '):
                body = '\n'.join(lines[1:]).strip()
            if body:
                description_html = _store_markdown(body)
                # collection markdown has no implicit dataset — plot: tokens
                # must carry &db=<group>/<file>.
                description_html = _expand_plot_thumbnails(description_html, default_db=None)

        layers = list(db.get('layers', {}).keys())
        embeddings = list(db.get('embeddings', {}).keys())
        file_id = db.get('file_id', '')

        # Description (one-line summary) — moved from a grey sub-line under
        # the name to a title= tooltip on the link itself.
        description_summary = (db.get('description') or db.get('summary') or '').strip()

        datasets.append({
            'name': db.get('title') or file_id,
            'file_id': file_id,
            'browse_id': file_id,
            'subfolder': None,
            'n_obs': db.get('n_cells'),
            'n_vars': db.get('n_genes'),
            'modified': _modified_ts(db),
            'layers': layers,
            'embeddings': embeddings,
            'has_metadata': True,
            'has_duckdb': True,
            'update_pending': False,
            'description': description_summary,
            'pub_icon': _access_pub_icon(db.get('access'), pub_status),
            'dataset_date': _dataset_date(db, group_name=group_folder,
                                          publication_status=pub_status),
            'tissue_rank': _tissue_sort_key(_as_list(db.get('tissue'))),
            'organism':        _summarize_meta_field([db], 'organism',        abbrev_map=_ORGANISM_ABBREV),
            'technology':      _summarize_meta_field([db], 'technology',      abbrev_map=_TECHNOLOGY_ABBREV),
            'celltype':        _summarize_meta_field([db], 'celltype',        abbrev_map=_CELLTYPE_ABBREV),
            'suspension_type': _summarize_meta_field([db], 'suspension_type', abbrev_map=_SUSPENSION_ABBREV),
            'tissue':          _summarize_meta_field([db], 'tissue',          abbrev_map=_TISSUE_ABBREV),
            'disease':         _summarize_meta_field([db], 'disease',         abbrev_map=_DISEASE_ABBREV),
            'access':          _summarize_meta_field([db], 'access',          abbrev_map=_ACCESS_ABBREV),
            'source':          _summarize_meta_field([db], 'source',          abbrev_map=_SOURCE_ABBREV),
            'organism_chips':  _organism_chips(db.get('organism')),
            'tech_class':      _tech_class(db.get('technology')),
            # External resources — surfaced as small link icons after the name.
            'doi':             _as_list(db.get('doi')),
            'link':            _safe_links(db.get('link')),
            'accession':       db.get('accession'),
            'accession_url':   _accession_url(str(db.get('accession'))) if db.get('accession') else None,
            # Caveats summary → ⚠ badge next to the dataset name; folder.html
            # only needs (n, max_level), not the full body (that lives on the
            # dataset page).
            'caveats_summary': _summarize_caveats(_shown_caveats(db.get('caveats')) or None),
            # is_secondary: true when the dataset contains cells that also
            # appear in other deposits (re-aggregated collection). Sourced from
            # the per-dataset .md frontmatter via the REST API. Defensive .get()
            # so a rescan-lagging API still renders (the badge just stays off).
            'is_secondary': bool(db.get('is_secondary')),
            # QC companion (API 2.47): marked in the dataset table like a reanalysis
            'qc': db.get('designation') == 'qc' or db.get('qc') is True,
            'qc_of': db.get('qc_of'),
            'version':         (str(db.get('version')).strip() or None) if db.get('version') else None,
            # Dataset status (visibility, agreement, owner): columns and row filters when they vary.
            'status':          dataset_status(db),
        })

    # Constant-across-collection fields → header pills; varying fields → columns.
    # (field, abbrev_map, css class, human label)
    _coll_fields = [
        ('organism',        _ORGANISM_ABBREV,    '',        'organism'),
        ('technology',      _TECHNOLOGY_ABBREV,  'tech',    'technology'),
        ('celltype',        _CELLTYPE_ABBREV,    'cell',    'cell type'),
        ('tissue',          _TISSUE_ABBREV,      'tissue',  'tissue'),
        ('disease',         _DISEASE_ABBREV,     'disease', 'disease'),
        ('suspension_type', _SUSPENSION_ABBREV,  'prep',    'prep'),
        ('access',          _ACCESS_ABBREV,      'icon',    'access'),
        ('source',          _SOURCE_ABBREV,      'icon',    'source'),
    ]
    # `tissue` has its own dedicated column and `suspension_type` (prep) info
    # is folded into the Tech tooltip — neither should appear as a header
    # context pill, and the tissue column must render unconditionally.
    _NO_HEADER_PILL = {'tissue', 'suspension_type'}
    _ALWAYS_COLUMN = {'tissue'}
    header_pills: List[Dict] = []
    var_fields: List[str] = []
    for field, abbrev_map, css, label in _coll_fields:
        summary = _summarize_meta_field(group_dbs, field, abbrev_map=abbrev_map)
        abbrev, full = summary['abbrev'], summary['full']
        if field in _ALWAYS_COLUMN:
            # Column shows regardless of variability (Tissue column stays even
            # when constant across the collection). Skip for empty groups —
            # no datasets means no table, and the empty-group contract
            # returns an empty var_fields.
            if group_dbs:
                var_fields.append(field)
            continue
        if field in _NO_HEADER_PILL:
            # No header pill; fall back to the mix→column behaviour so the
            # column still appears when the field actually varies.
            if abbrev == 'mix':
                var_fields.append(field)
            continue
        if field == 'access':
            # The access tier is part of the collection status line (#coll-status), never a pill; a mix of
            # tiers gets an Access column with the badge per dataset (and its filter).
            if len({dataset_tier(db) for db in group_dbs}) > 1:
                var_fields.append('tier')
            continue
        if abbrev and abbrev != 'mix':
            # single shared value across the whole collection → header pill
            is_icon = css == 'icon'
            # source 'internal' means lab-generated, not private: say so instead of the stored word
            shown = _SOURCE_WORDS.get(full.lower(), full) if field == 'source' else display_value(full)
            header_pills.append({
                'cls': css,
                'text': f'{abbrev} {shown}' if is_icon else shown,
                'title': f'{label}, {full}',
            })
        elif abbrev == 'mix':
            var_fields.append(field)   # differs between datasets → keep column

    # Newest-first by canonical dataset_date (published year OR upload mtime);
    # ties broken by name ASC.
    datasets.sort(key=lambda d: (-(d.get('dataset_date') or {}).get('sort_ts', 0.0), d['name']))

    # Agreement and owner: one value for the whole collection reads in the status line; more than one gets a column.
    status_mix = collection_status(group_dbs)
    for field, key in (('agreement', 'agreements'), ('owner', 'owners')):
        if len(status_mix[key]) > 1:
            var_fields.append(field)

    collection_meta = {
        'pills': header_pills,
        'var_fields': var_fields,
        'publication_status': pub_status,
        'status': status_mix if group_dbs else None,
    }
    return datasets, description_html, collection_meta


# ── routes ─────────────────────────────────────────────────────────────────────

@router.get("/collections", response_class=HTMLResponse)
def index(request: Request):
    """The collection list ("Browse by dataset"; the landing page until the front door took /).

    UX shortcut: when the (post-filter) catalog contains exactly one
    collection, skip the overview and redirect straight into that
    collection's folder page.  The user can opt out — or simply land on
    the overview while searching — by appending **any** query string
    (e.g. ``/?all=1``, ``/?search=foo``); a non-empty query string
    suppresses the auto-redirect.  Zero collections → the empty-catalog
    page renders as before; two or more → the normal overview.
    """
    try:
        collections = get_collection_list(_api_url(request))
    except Exception as error:
        collections = []
        print(f"API error: {error}")

    # Auto-jump into the only collection.  Use the same list the overview
    # would render (already filtered for visibility / inactives upstream)
    # so a hidden second group can't trigger an unexpected redirect.  Any
    # query string (?all=1, ?search=…, …) opts out.
    if len(collections) == 1 and not request.url.query:
        target = f"/browse/{url_quote(collections[0]['browse_id'])}"
        return RedirectResponse(url=target, status_code=302)

    total_datasets = sum(c['dataset_count'] for c in collections)
    total_cells = sum(c['total_cells'] for c in collections if c['total_cells']) or None

    filter_options = get_filter_options(collections)
    tissue_tree = build_tissue_tree(collections)
    facet_defaults = landing_facet_defaults(collections)
    landing_access_marks(collections)
    for coll in collections:
        coll['tags'] = _landing_tags(coll.get('facets') or {}, facet_defaults)
        coll['display_title'] = coll.get('paper_title') or coll.get('name') or coll.get('group_id')
        coll['authors_label'] = _authors_label(coll.get('first_author'), coll.get('last_author'))
        coll['cells_label'] = _cells_label(coll.get('total_cells'))
        coll['landing_index'] = {
            'gid': coll.get('group_id'),
            'text': coll.get('search_text') or '',
            'facets': coll.get('facets') or {},
            'added': coll.get('added') or '',
            'year': coll.get('paper_year') or '',
            'cells': coll.get('total_cells') or 0,
            'name': coll.get('display_title') or '',
        }

    return templates.TemplateResponse(request, "index.html", {
        "folders": collections,
        "total_datasets": total_datasets,
        "total_folders": len(collections),
        "total_cells": total_cells,
        "filter_options": filter_options,
        "tissue_tree": tissue_tree,
        "facet_defaults": {k: sorted(v) for k, v in facet_defaults.items()},
        "landing_facets": LANDING_FACETS,
        # Access tier chips only when the visitor sees more than one tier: a visitor without a login sees
        # public data only, where the Internal and Private chips would always be empty.
        "show_tier_filter": len({tier for coll in collections
                                 for tier in (coll.get('facets') or {}).get('tier') or []}) > 1,
    })



# ── Front door: search box, browse by disease / cell type (2026-10-26; front door approved 2026-10-27) ──
#
# "/" (or /home) is the front page for biologists: the logo, one search box (GET /api/search), one line of
# browse links and two example questions that appear after a minute without activity. The collection list
# it replaced lives at /collections ("Browse by dataset"). The browse pages are computed from GET /databases
# on behalf of the visitor (_api_get forwards the identity), so counts and lists hold exactly the datasets that
# visitor may see. Rules: lib/catalog_search.py.

# Query parameters of the old landing page (the collection list); a link that carries one goes there.
_COLLECTION_LIST_PARAMS = ('q', 'org', 'cell', 'tissue', 'method', 'disease', 'vis', 'tier', 'agreement', 'owner',
                           'sort', 'view', 'search')

# Two example questions under the search box. Each runs as a search; checked on the dev catalogue
# (2026-10-26) to return the gene and datasets for a visitor who is not signed in.
FRONT_DOOR_EXAMPLES: List[Dict[str, str]] = [
    {'text': "TREM2 expression in microglia across Alzheimer's datasets",
     'q': "TREM2 expression in microglia across Alzheimer's datasets"},
    {'text': 'Which datasets have APOE4 carriers?',
     'q': 'Which datasets have APOE4 carriers?'},
]

# The examples appear only after this long without activity on the front page (keys, pointer, scroll, touch,
# focus in the search box); any activity restarts the wait.
FRONT_DOOR_EXAMPLES_DELAY_MS = 60_000

_BROWSE_KINDS = {
    'disease': {'path': '/diseases', 'view': 'browse-disease', 'title': 'Browse by disease',
                'noun': 'disease', 'nouns': 'diseases', 'field': 'disease'},
    'celltype': {'path': '/cell-types', 'view': 'browse-celltype', 'title': 'Browse by cell type',
                 'noun': 'cell type', 'nouns': 'cell types', 'field': 'cell type'},
}


def _front_door_databases(request: Request) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """The datasets the visitor may see, and an error sentence when the API did not answer."""
    try:
        return _all_databases(_api_url(request)), None
    except Exception as error:
        print(f"API error: {error}")
        return [], 'The catalogue could not be loaded just now. Try again in a minute.'


# What "/" shows: the front door, or the one collection a site names in web_home_collection (anthive.yaml,
# env ANTHIVE_WEB_HOME_COLLECTION; lib/config.get_web_home_collection). Read once; tests set the list.
_home_collection_cfg: List[str] = []
_HOME_COLLECTION_WARNED: set = set()


def _home_collection() -> str:
    """The configured landing collection ('' = the front door)."""
    if not _home_collection_cfg:
        try:
            from config import get_web_home_collection, load_config  # noqa: PLC0415
            _home_collection_cfg.append(get_web_home_collection(load_config()))
        except Exception as error:  # noqa: BLE001 - config unavailable or invalid: the front door
            print(f"web_home_collection not used: {error}")
            _home_collection_cfg.append('')
    return _home_collection_cfg[0]


def _home_collection_browse_id(databases: List[Dict[str, Any]], wanted: str) -> Optional[str]:
    """Browse id (group_id) of the collection ``wanted`` names (folder name or group_id, case ignored), when
    one of the visitor's datasets belongs to it; None when the visitor may not see it or it does not exist."""
    folded = wanted.strip().casefold()
    for db in databases:
        group_id = str(db.get('group_id') or str(db.get('id', '')).split('/')[0])
        folder = str((db.get('collection') or {}).get('group') or '')
        if folded in (group_id.casefold(), folder.casefold()):
            return group_id
    return None


def _render_front_door(request: Request, error: Optional[str] = None) -> HTMLResponse:
    return templates.TemplateResponse(request, "front_door.html", {
        "examples": [dict(example, href='/search?' + urlencode({'q': example['q']}))
                     for example in FRONT_DOOR_EXAMPLES],
        "examples_delay_ms": FRONT_DOOR_EXAMPLES_DELAY_MS,
        "animated_logo": _ANIMATED_LOGO_DATA_URI,
        "animated_logo_still": _ANIMATED_LOGO_STILL_DATA_URI,
        "error": error,
        "front_door": True,      # base.html leaves out the top-bar search button here
    })


@router.get("/", response_class=HTMLResponse)
def front_door(request: Request):
    """The landing page: the configured home collection, else the front door (logo, search box, one
    browse line, example questions that appear after a minute without activity).

    A query string of the old landing page (``?q=``, ``?disease=``, ``?view=table``, ...) redirects to
    the collection list so old links keep working. With ``web_home_collection`` set, "/" redirects to that
    collection's page when the visitor may see it; otherwise a site with a single visible collection still
    jumps straight into it, as the landing page always did. Any other query string (``/?all=1``) opts out
    of both; ``/home`` always shows the front door.
    """
    params = request.query_params
    if any(name in params for name in _COLLECTION_LIST_PARAMS):
        return RedirectResponse(url='/collections?' + request.url.query, status_code=302)
    if request.url.query:
        return _render_front_door(request)
    databases, error = _front_door_databases(request)
    wanted = _home_collection()
    if wanted and not error:
        target = _home_collection_browse_id(databases, wanted)
        if target:
            return RedirectResponse(url=f"/browse/{url_quote(target)}", status_code=302)
        if wanted not in _HOME_COLLECTION_WARNED:
            _HOME_COLLECTION_WARNED.add(wanted)
            print(f"WARNING web_home_collection {wanted!r}: not in the catalogue or not visible to this "
                  f"visitor; showing the front door (logged once)")
    groups = sorted({db.get('group_id') or str(db.get('id', '')).split('/')[0] for db in databases})
    if len(groups) == 1:
        return RedirectResponse(url=f"/browse/{url_quote(groups[0])}", status_code=302)
    return _render_front_door(request, error)


@router.get("/home", response_class=HTMLResponse)
def front_door_home(request: Request):
    """The front door itself, whatever "/" opens on this site (no redirects, no catalogue call)."""
    return _render_front_door(request)


def _search_dataset_href(row: Dict[str, Any]) -> str:
    return f"/browse/{url_quote(str(row.get('group_id') or ''))}/{url_quote(str(row.get('file_id') or ''))}"


_MATCHED_IN_WORDS = {'title': 'title', 'collection': 'collection', 'disease': 'disease',
                     'cell type': 'cell type', 'organism': 'organism', 'tissue': 'tissue',
                     'technology': 'method', 'cell annotations': 'cell annotations',
                     'description': 'description'}


_SEARCH_TOP_N = 5          # rows per group on the mixed results page; "show all N" opens one group
_SEARCH_GROUP_ORDER = ('genes', 'datasets', 'collections', 'genesets', 'papers', 'artefacts', 'facets', 'help')
_SEARCH_GROUP_TITLES = {'genes': 'Genes', 'datasets': 'Datasets', 'collections': 'Collections',
                        'genesets': 'Gene sets', 'papers': 'Papers', 'artefacts': 'Artefacts',
                        'facets': 'Facets', 'help': 'Help'}
# (singular, plural) for counts in the summary line and the "show all" links
_SEARCH_GROUP_NOUNS = {'genes': ('gene', 'genes'), 'datasets': ('dataset', 'datasets'),
                       'collections': ('collection', 'collections'), 'genesets': ('gene set', 'gene sets'),
                       'papers': ('paper', 'papers'), 'artefacts': ('artefact', 'artefacts'),
                       'facets': ('facet', 'facets'), 'help': ('help entry', 'help entries')}
_ARTEFACT_KIND_WORDS = {'de_table': 'DE table', 'figure': 'figure', 'table': 'table', 'notebook': 'notebook',
                        'report': 'report', 'model': 'model', 'other': 'file'}


_PAPER_MATCHED_WORDS = {'citekey': 'citekey', 'title': 'title', 'authors': 'authors', 'journal': 'journal',
                        'doi': 'DOI', 'keywords': 'keywords', 'summary': 'summary', 'fulltext': 'full text'}
_SECTION_WORDS = {'figure_legend': 'figure legend'}


def _snippet_markup(snippet: Any) -> Markup:
    """A passage snippet from the API as safe HTML: every part escaped, only the <mark> highlights kept."""
    parts = re.split(r'(</?mark>)', str(snippet or ''))
    return Markup(''.join(part if part in ('<mark>', '</mark>') else html_lib.escape(html_lib.unescape(part))
                          for part in parts))


def _section_word(section: Any) -> str:
    text = str(section or '').strip()
    return _SECTION_WORDS.get(text, text.replace('_', ' '))


def _page_range(start: Any, end: Any) -> str:
    if not start:
        return ''
    return f"p. {start}" if not end or end == start else f"pp. {start}-{end}"


def _search_status(row: Dict[str, Any]) -> Dict[str, Any]:
    """The tier badges and PI chips of a dataset or collection search result (API 2.54: `access_tier` + `owner`
    on datasets, `access_tiers` + `owners` on collections). Empty for an older API, which sends neither: a
    guessed tier would be wrong for most rows."""
    if 'access_tier' in row:
        tiers = [dataset_tier(row)]
        owners = [row.get('owner')]
    elif 'access_tiers' in row:
        tiers = [tier for tier in ACCESS_TIERS if tier in (row.get('access_tiers') or [])]
        owners = list(row.get('owners') or [])
    else:
        return {'tiers': [], 'pis': []}
    return {'tiers': tiers, 'pis': [owner_label(owner) for owner in owners] or ([''] if tiers else [])}


def _search_rows(kind: str, result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Result rows of one group in one shape: title, href, meta (short strings), note, mark."""
    rows: List[Dict[str, Any]] = []
    for row in result.get(kind) or []:
        if kind == 'genes':
            n = row.get('n_datasets') or 0
            rows.append({'title': row['gene'], 'href': '/genes/' + url_quote(row['gene'], safe=''),
                         'meta': [f"in {n} dataset{'' if n == 1 else 's'}"], 'note': '', 'mark': ''})
        elif kind == 'datasets':
            meta = [row.get('collection') or '', ', '.join(row.get('organism') or []), ', '.join(row.get('tissue') or []),
                    ', '.join(row.get('cell_types') or []), ', '.join(row.get('diseases') or []),
                    (format_number_count(row.get('n_cells')) + ' cells') if row.get('n_cells') else '']
            matched = [_MATCHED_IN_WORDS.get(m, m) for m in row.get('matched_in') or []]
            rows.append({'title': row.get('title') or row.get('db_id'), 'href': _search_dataset_href(row),
                         'meta': [m for m in meta if m], 'note': ('found in ' + ', '.join(matched)) if matched else '',
                         'mark': 'reanalysis' if row.get('designation') == 'reanalysis' else '',
                         'source': copied_source(row), **_search_status(row)})
        elif kind == 'collections':
            n, hit = row.get('n_datasets') or 0, row.get('n_matching') or 0
            meta = ['analysis collection' if row.get('kind') == 'analysis' else f"{n} dataset{'' if n == 1 else 's'}",
                    str(row.get('year') or ''), row.get('summary') or '']
            rows.append({'title': row.get('title') or row.get('group_id'),
                         'href': '/browse/' + url_quote(str(row.get('group_id') or ''), safe=''),
                         'meta': [m for m in meta if m],
                         'note': (f"{hit} matching dataset{'' if hit == 1 else 's'}" if hit else 'found in the collection'),
                         'mark': '', **_search_status(row)})
        elif kind == 'genesets':
            meta = [f"{row.get('study')}, {row.get('experiment')}",
                    f"{row.get('n_genes')} genes" if row.get('n_genes') else '', row.get('description') or '']
            rows.append({'title': row.get('display_name') or row.get('name'),
                         'href': '/genesets/' + '/'.join(url_quote(str(row.get(k) or ''), safe='')
                                                         for k in ('study', 'experiment', 'name')),
                         'meta': [m for m in meta if m], 'note': '', 'mark': ''})
        elif kind == 'papers':
            n = row.get('n_datasets') or 0
            meta = [row.get('citation') or row.get('first_author') or '', row.get('journal') or '',
                    f"{n} linked dataset{'' if n == 1 else 's'}" if n else '']
            matched = [_PAPER_MATCHED_WORDS.get(m, m) for m in row.get('matched_in') or []]
            passages = [{'snippet': _snippet_markup(p.get('snippet')), 'section': _section_word(p.get('section')),
                         'pages': _page_range(p.get('page_start'), p.get('page_end'))}
                        for p in (row.get('passages') or [])[:3]]
            n_passages = int(row.get('n_passages') or 0)
            rows.append({'title': row.get('title') or row.get('citekey'),
                         'href': '/papers/' + url_quote(str(row.get('citekey') or ''), safe=''),
                         'meta': [m for m in meta if m], 'note': ('found in ' + ', '.join(matched)) if matched else '',
                         'mark': '', 'passages': passages,
                         'more_passages': n_passages - len(passages) if n_passages > len(passages) else 0})
        elif kind == 'artefacts':
            belongs = row.get('db_id') or row.get('group_id') or ''
            meta = [_ARTEFACT_KIND_WORDS.get(row.get('kind') or '', row.get('kind') or ''),
                    f'belongs to {belongs}' if belongs else '', (row.get('updated') or '')[:10],
                    safe_markdown.plain(row.get('description') or '')]
            rows.append({'title': row.get('title') or row.get('artefact_id'),
                         'href': '/artefacts/' + '/'.join(url_quote(str(row.get(k) or ''), safe='')
                                                          for k in ('group_id', 'scope', 'artefact_id')),
                         'meta': [m for m in meta if m], 'note': '', 'mark': 'withdrawn' if row.get('withdrawn') else ''})
        elif kind == 'facets':
            n = row.get('n_datasets') or 0
            rows.append({'title': row.get('label') or row.get('column'),
                         'href': '/facets/' + url_quote(str(row.get('column') or ''), safe=''),
                         'meta': [m for m in (f"in {n} dataset{'' if n == 1 else 's'}", row.get('summary') or '') if m],
                         'note': '', 'mark': ''})
        elif kind == 'help':
            where = 'glossary term' if row.get('kind') == 'term' else (
                f"help, part of {row['parent']}" if row.get('parent') else 'help topic')
            rows.append({'title': row.get('title'), 'href': '/help#' + url_quote(str(row.get('anchor') or ''), safe=''),
                         'meta': [m for m in (where, row.get('summary') or '') if m], 'note': '', 'mark': ''})
    return rows


def format_number_count(value: Any) -> str:
    return _short_count(value) if value else ''


@router.get("/search", response_class=HTMLResponse)
def search_view(request: Request, q: str = '', kind: str = ''):
    """Search results for everything the site has, grouped by kind (GET /api/search): the top few per group
    and a "show all N" link that opens one group (``?kind=``). Empty groups are left out."""
    query = (q or '').strip()[:300]
    if not query:
        return RedirectResponse(url='/home', status_code=302)
    only = kind if kind in _SEARCH_GROUP_ORDER else ''
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    try:
        params = {'q': query, 'limit': 500 if only else 50, **({'kind': only} if only else {})}
        result = _api_get(_api_url(request), '/search?' + urlencode(params), timeout=30)
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        error = ('This server does not offer search yet (it needs API 2.48). Use the collection list '
                 'or the gene page instead.' if status in (404, 405, None) else
                 'The search did not answer. Try again in a minute.')
    except Exception as exc:
        print(f"API error: {exc}")
        error = 'The search did not answer. Try again in a minute.'
    groups: List[Dict[str, Any]] = []
    if result:
        hide = set()
        if not _ui()['facets']:
            hide.add('facets')
        if not _library_available(request):
            hide.add('papers')
        for key in _SEARCH_GROUP_ORDER:
            if key in hide or result.get(key) is None or (only and key != only):
                continue
            rows = _search_rows(key, result)
            total = len(rows) if key == 'genes' else int(result.get(f'n_{key}') or len(rows))
            if not total:
                continue
            singular, plural = _SEARCH_GROUP_NOUNS[key]
            groups.append({'key': key, 'title': _SEARCH_GROUP_TITLES[key], 'n': total,
                           'noun': singular if total == 1 else plural, 'plural': plural,
                           'rows': rows if only else rows[:_SEARCH_TOP_N],
                           'more_href': ('/search?' + urlencode({'q': query, 'kind': key}))
                           if not only and total > _SEARCH_TOP_N else ''})
    return templates.TemplateResponse(request, "search.html", {
        "q": query,
        "only": only,
        "only_title": _SEARCH_GROUP_TITLES.get(only, ''),
        "result": result,
        "groups": groups,
        "error": error,
    })


def _browse_view(request: Request, kind: str, key: Optional[str] = None) -> HTMLResponse:
    meta = _BROWSE_KINDS[kind]
    databases, error = _front_door_databases(request)
    counts = catalog_search.browse_counts(databases, kind)
    entry = None
    rows: List[Dict[str, Any]] = []
    if key is not None:
        wanted = catalog_search.fold(key)
        entry = next((e for e in counts['entries'] if e['key'] == wanted), None)
        if entry is None and not error:
            return _error_page(request, f"No dataset you can see is recorded with the {meta['noun']} '{key}'.",
                               hint=f"See all {meta['nouns']} with datasets.",
                               back=(meta['path'], meta['title']))
        rows = [dict(row, href=_search_dataset_href(row), source=copied_source(row))
                for row in catalog_search.browse_datasets(databases, kind, wanted)]
    for item in counts['entries']:
        item['href'] = meta['path'] + '/' + url_quote(item['key'], safe='')
    return templates.TemplateResponse(request, "browse.html", {
        "kind": kind, "meta": meta, "counts": counts, "entry": entry, "rows": rows, "error": error,
    })


@router.get("/diseases", response_class=HTMLResponse)
def browse_diseases(request: Request):
    """Dataset counts per disease (the ``disease`` field of each dataset)."""
    return _browse_view(request, 'disease')


@router.get("/diseases/{key:path}", response_class=HTMLResponse)
def browse_disease(request: Request, key: str):
    """The datasets recorded with one disease."""
    return _browse_view(request, 'disease', key)


@router.get("/cell-types", response_class=HTMLResponse)
def browse_celltypes(request: Request):
    """Dataset counts per cell type (the dataset-level ``celltype`` field)."""
    return _browse_view(request, 'celltype')


@router.get("/cell-types/{key:path}", response_class=HTMLResponse)
def browse_celltype(request: Request, key: str):
    """The datasets recorded with one cell type."""
    return _browse_view(request, 'celltype', key)


# auth block (mode, admins) read once; tests set _auth_settings_cfg. A config that cannot be read
# behaves like mode null: groups from the proxy decide.
_auth_settings_cfg: List[Dict[str, Any]] = []


def _auth_settings() -> Dict[str, Any]:
    if not _auth_settings_cfg:
        try:
            from config import get_auth_settings  # noqa: PLC0415
            _auth_settings_cfg.append(get_auth_settings())
        except Exception as error:  # noqa: BLE001
            print(f"WARNING: auth settings unreadable, admin pages go by Remote-Groups only: {error}",
                  file=sys.stderr)
            _auth_settings_cfg.append({'mode': None, 'admins': set()})
    return _auth_settings_cfg[0]


def _is_admin(request: Request) -> bool:
    """Whether the caller is an admin, by ant-serve's rule (``_require_admin``, which stays the
    authoritative write gate): never in auth.mode none; a member of ``admins`` in Remote-Groups
    (case ignored); in basic mode, where the proxy sends no groups, a Remote-User named in
    ``auth.admins``. The proxy sets these headers from the session; un-proxied access has none.
    This only gates SHOWING/serving the admin UI. The rule is ``auth_rules.headers_are_admin``."""
    return auth_rules.headers_are_admin(request.headers, _auth_settings())


# The admin page for local Authelia accounts (doc/DESIGN_user_admin.md): on only with auth.mode authelia
# (or undeclared, a host install) and accounts_url set, the same rule ant-serve registers its routes by.
# Read once; tests set _user_admin_cfg. A config that cannot be read turns the page off.
_user_admin_cfg: List[Dict[str, Any]] = []


def _user_admin_settings() -> Dict[str, Any]:
    if not _user_admin_cfg:
        try:
            from config import get_user_admin_settings  # noqa: PLC0415
            _user_admin_cfg.append(get_user_admin_settings())
        except Exception as error:  # noqa: BLE001
            print(f"WARNING: user admin settings unreadable, the Users page is off: {error}", file=sys.stderr)
            _user_admin_cfg.append({'enabled': False, 'accounts_url': '', 'mode': 'off', 'reset_by_mail': False})
    return _user_admin_cfg[0]


def _user_admin_on() -> bool:
    """Whether this site has the Users page at all (independent of who asks)."""
    return bool(_user_admin_settings().get('enabled')) and _auth_settings()['mode'] in ('authelia', None)


def _user_admin_link(request: Request) -> bool:
    """The Users entry in the user menu: admins only, and only where the page exists."""
    return _user_admin_on() and _is_admin(request)


def _require_user_admin(request: Request) -> None:
    """Route dependency of /admin/users: 404 where the page does not exist, 403 for anyone but an admin.
    ant-serve's routes are the authoritative gate; this only decides whether the page is served."""
    from fastapi import HTTPException  # noqa: PLC0415
    if not _user_admin_on():
        raise HTTPException(status_code=404, detail='not found')
    if not _is_admin(request) or not (request.headers.get('remote-user') or '').strip():
        raise HTTPException(status_code=403, detail='Only admins can manage user accounts.')


templates.env.globals['user_admin_link'] = _user_admin_link


# Files hidden from any downloads listing across the site — internal artifacts
# users shouldn't reach for. Kept in one place so filter logic can't drift.
_DOWNLOAD_HIDE_SUFFIXES = ('.duckdb', '.h5ad.mus', '.md', '.inactive')
_DOWNLOAD_HIDE_INFIX = '.layer.'          # x.layer.<name>.parquet sidecars


def _is_download_hidden(name: str) -> bool:
    """True if ``name`` should be hidden from any UI downloads list."""
    if not name or name.startswith(('_', '.')):
        return True
    lower = name.lower()
    if any(lower.endswith(suffix) for suffix in _DOWNLOAD_HIDE_SUFFIXES):
        return True
    if _DOWNLOAD_HIDE_INFIX in lower and lower.endswith('.parquet'):
        return True
    return False


def _resolve_static_dir(group_key: str, api_url: str) -> Optional[Path]:
    """Return the on-disk static/ folder for a collection.

    `group_key` can be either the short browse-id (e.g. `S25`) or the
    friendly folder name (`Sierksma2025`). Both map to
    `data/h5adstore/<friendly>/static/` — we try the key as-is first, then
    look it up in the API catalog (``api_url``, the app's ``state.api_url``) by matching group_id.
    """
    candidate = _H5ADSTORE_ROOT / group_key / 'static'
    try:
        if candidate.is_dir():
            return candidate
    except OSError:
        pass
    # Resolve short → friendly via the catalog. Best-effort.
    try:
        for db in _all_databases(api_url):
            if (db.get('group_id') or db['id'].split('/')[0]) == group_key:
                friendly = (db.get('collection') or {}).get('group')
                if friendly:
                    fpath = _H5ADSTORE_ROOT / friendly / 'static'
                    try:
                        if fpath.is_dir():
                            return fpath
                    except OSError:
                        pass
                break
    except Exception:
        pass
    return None


def _group_static_files(group_id: str, api_url: str) -> List[Dict]:
    """List files under data/h5adstore/{group}/static/ eligible for download.

    Returns a list of ``{name, size_bytes}`` sorted by name. Empty when the
    folder does not exist or contains only hidden entries. Accepts either
    short browse-id (S25) or friendly folder name (Sierksma2025).
    """
    static_dir = _resolve_static_dir(group_id, api_url)
    if static_dir is None:
        return []
    out: List[Dict] = []
    try:
        for entry in sorted(static_dir.iterdir()):
            if not entry.is_file():
                continue
            if _is_download_hidden(entry.name):
                continue
            try:
                size = entry.stat().st_size
            except OSError:
                size = None
            out.append({'name': entry.name, 'size_bytes': size})
    except OSError:
        return []
    return out


# ── Artefacts (REST 2.47, doc/DESIGN_artefacts.md) ─────────────────────────────
#
# Versioned analysis files of a dataset or a collection. The API decides who sees what; every fetch goes out
# as the visitor (identity headers kept, so owners and admins get the purge controls the API would accept).
# Titles, descriptions and change notes are written by depositors: plain text or safe_markdown, never raw.

ARTEFACT_KIND_LABELS = {'de_table': 'DE table', 'figure': 'Figure', 'table': 'Table', 'notebook': 'Notebook',
                        'report': 'Report', 'model': 'Model', 'other': 'Other'}
_ARTEFACT_SEGMENT_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}')


def _artefact_row(item: Dict[str, Any]) -> Dict[str, Any]:
    """One row of an artefact list (the API summary, display-ready)."""
    group_id, scope, artefact_id = item.get('group_id'), item.get('scope'), item.get('artefact_id')
    return {
        'title': safe_markdown.plain(item.get('title')) or artefact_id,
        'artefact_id': artefact_id, 'ref': item.get('ref'), 'kind': item.get('kind'),
        'kind_label': ARTEFACT_KIND_LABELS.get(item.get('kind') or '', item.get('kind') or ''),
        'scope': scope, 'db_id': item.get('db_id'), 'latest': item.get('latest'),
        'versions_live': item.get('versions_live') or 0, 'updated': item.get('updated'),
        'size_bytes': item.get('size_bytes'), 'internal': item.get('access') == 'internal',
        'url': f"/artefacts/{url_quote(str(group_id))}/{url_quote(str(scope))}/{url_quote(str(artefact_id))}",
    }


def _artefact_rows(request: Request, **params: str) -> List[Dict[str, Any]]:
    """The artefacts the visitor sees (``db_id`` or ``group_id``), [] when the API has none or errors."""
    query = urlencode({**{key: value for key, value in params.items() if value}, 'limit': 200})
    try:
        payload = _api_get_as_user(request, _api_url(request), f'/artefacts?{query}') or {}
    except Exception:
        return []
    return [_artefact_row(item) for item in payload.get('artefacts') or [] if isinstance(item, dict)]


def _may_purge(request: Request, owner: Optional[str], uploader: Optional[str]) -> bool:
    """Show the purge form to the artefact's owner, the version's uploader and admins (the API decides)."""
    user = (request.headers.get('Remote-User') or '').strip()
    return bool(user) and (_is_admin(request) or user in {owner, uploader})


def _artefact_view(request: Request, detail: Dict[str, Any], version_payload: Optional[Dict[str, Any]],
                   versions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The context of artefact.html: the shown version's manifest made safe for display."""
    shown = version_payload or {'version': detail.get('latest'), 'manifest': detail.get('manifest'),
                                'files': detail.get('files') or []}
    manifest = shown.get('manifest') or {}
    declared = manifest.get('declared') or {}
    recorded = manifest.get('recorded') or {}
    made_from = []
    for entry in manifest.get('made_from') or []:
        db_id = entry.get('db_id') if isinstance(entry, dict) else None
        if db_id and '/' in str(db_id):
            group, file_id = str(db_id).split('/', 1)
            made_from.append({'db_id': db_id, 'version': entry.get('dataset_version'),
                              'url': f"/browse/{url_quote(group)}/{url_quote(file_id)}"})
        else:
            made_from.append({'db_id': None, 'version': None,
                              'hidden': (entry or {}).get('hidden') or 'made from a dataset you cannot see'})
    code = declared.get('code') or {}
    files = []
    for item in shown.get('files') or []:
        preview = item.get('preview') or ''
        files.append({'name': item.get('name'), 'size': item.get('size'), 'role': item.get('role'),
                      'download': '/api' + str(item.get('download') or ''),
                      'preview_image': '/api' + preview if preview.endswith('.webp') else None,
                      'preview_text': '/api' + preview if preview.endswith('.txt') else None})
    owner = detail.get('owner')
    rows = []
    for entry in versions:
        rows.append({**entry, 'is_shown': entry.get('version') == shown.get('version'),
                     'purge_reason': safe_markdown.plain(entry.get('purge_reason')),
                     'delete_reason': safe_markdown.plain(entry.get('delete_reason'))})
    purge = shown.get('purge') if isinstance(shown.get('purge'), dict) else None
    group_id, scope, artefact_id = detail.get('group_id'), detail.get('scope'), detail.get('artefact_id')
    return {
        'title': safe_markdown.plain(manifest.get('title') or detail.get('title')) or artefact_id,
        'description_html': safe_markdown.render(manifest.get('description')),
        'change_note_html': safe_markdown.render(manifest.get('change_note')),
        'kind_label': ARTEFACT_KIND_LABELS.get(detail.get('kind') or '', detail.get('kind') or ''),
        'ref': detail.get('ref'), 'group_id': group_id, 'scope': scope, 'artefact_id': artefact_id,
        'db_id': detail.get('db_id'), 'latest': detail.get('latest'), 'shown': shown.get('version'),
        'internal': detail.get('access') == 'internal', 'owner': owner, 'created': detail.get('created'),
        'made_from': made_from, 'files': files, 'versions': rows,
        'author': safe_markdown.plain(((declared.get('author') or {}).get('name'))),
        'declared_created': declared.get('created'),
        'code_repository': safe_markdown.safe_href(code.get('repository')),
        'code_commit': safe_markdown.plain(code.get('commit'), 64),
        'code_none': safe_markdown.plain(code.get('none')),
        'software': [f"{safe_markdown.plain(s.get('name'), 60)} {safe_markdown.plain(s.get('version'), 40)}".strip()
                     for s in declared.get('software') or [] if isinstance(s, dict)],
        'uploaded_by': recorded.get('uploaded_by'), 'published': recorded.get('published'),
        'approved_by': (recorded.get('approval') or {}).get('by') if isinstance(recorded.get('approval'), dict) else None,
        'de_tables': [{'study_id': t.get('study_id'), 'file': t.get('file'), 'contrast': t.get('de_contrast'),
                       'method': t.get('de_method')} for t in (manifest.get('de') or {}).get('tables') or []],
        'may_purge': _may_purge(request, owner, recorded.get('uploaded_by')),
        'withdrawn': ({'date': (detail.get('withdrawn') or {}).get('date'),
                       'by': (detail.get('withdrawn') or {}).get('by'),
                       'reason': safe_markdown.plain((detail.get('withdrawn') or {}).get('reason'))}
                      if isinstance(detail.get('withdrawn'), dict) else None),
        'shown_purge': ({'purged': purge.get('purged'), 'purged_by': purge.get('purged_by'),
                         'purge_reason': safe_markdown.plain(purge.get('purge_reason'))} if purge else None),
        'api_base': f"/api/artefacts/{url_quote(str(group_id))}/{url_quote(str(scope))}/{url_quote(str(artefact_id))}",
    }


@router.get("/artefacts/{group_id}/{scope}/{artefact_id}", response_class=HTMLResponse)
def artefact_page(request: Request, group_id: str, scope: str, artefact_id: str,
                        version: Optional[int] = None):
    """One artefact: what it is, what it was made from, its versions and files (preview view)."""
    for part in (group_id, scope, artefact_id):
        if not _ARTEFACT_SEGMENT_RE.fullmatch(part):
            return _error_page(request, "Artefact not found", 404)
    api_url = _api_url(request)
    base = f"/artefacts/{url_quote(group_id)}/{url_quote(scope)}/{url_quote(artefact_id)}"
    try:
        detail = _api_get_as_user(request, api_url, base) or {}
        versions = (_api_get_as_user(request, api_url, f"{base}/versions") or {}).get('versions') or []
    except Exception:
        return _error_page(request, "Artefact not found", 404,
                           hint="It does not exist, or you need to sign in to see it.")
    version_payload = None
    if version is not None and version != detail.get('latest'):
        if not 1 <= version <= 10000:
            return _error_page(request, "Artefact version not found", 404)
        try:
            version_payload = _api_get_as_user(request, api_url, f"{base}/v{version}")
        except Exception:
            version_payload = None
        if not version_payload:
            tomb = next((v for v in versions if v.get('version') == version), None)
            if tomb is None:
                return _error_page(request, "Artefact version not found", 404)
            version_payload = {'version': version, 'manifest': {}, 'files': [], 'purged': tomb}
    view = _artefact_view(request, detail, version_payload, versions)
    collection = group_id
    try:
        group = _api_get_as_user(request, api_url, f"/groups/{url_quote(group_id)}") or {}
        collection = safe_markdown.plain(group.get('title')) or group.get('group') or group_id
    except Exception:
        pass
    return templates.TemplateResponse(request, "artefact.html", {
        "a": view, "collection_name": collection, "purged_version": (version_payload or {}).get('purged'),
        "is_admin": _is_admin(request),
    })


# ── Dataset journal (REST 2.49.0, doc/DESIGN_dataset_journal.md) ───────────────
#
# Notes, reports and events per dataset, plus download counts. The API decides everything (who reads, who writes,
# who sets a status, who sees download names); every fetch goes out as the visitor. Note text, links and refs are
# user data: bodies through safe_markdown.render, everything else autoescaped, links through safe_markdown.safe_href.
# Writes are made by the page's script straight to /api (the proxy adds the identity there too).

JOURNAL_CATEGORY_LABELS = {
    'comment': 'comment', 'question': 'question', 'finding': 'finding', 'link': 'link', 'used-in': 'used in',
    'data-error': 'data error', 'annotation-concern': 'annotation concern', 'data-request': 'data request',
    'downloaded': 'downloaded', 'used-in-analysis': 'used in an analysis', 'artefact-made': 'artefact made',
    'deposited': 'deposited', 'version-published': 'new version',
}
JOURNAL_LINK_TYPE_LABELS = {'eln': 'ELN', 'doi': 'DOI', 'artefact': 'artefact', 'protocol': 'protocol',
                            'manuscript': 'manuscript', 'other': 'link'}
JOURNAL_STATUS_LABELS = {'open': 'open', 'acknowledged': 'acknowledged', 'fixed': 'fixed', 'declined': 'declined'}
JOURNAL_REF_LABELS = (('column', 'column'), ('value', 'value'), ('gene', 'gene'), ('genes', 'genes'),
                      ('cell_type', 'cell type'), ('evidence', 'evidence'))
#: categories a reply may have, and the reports that need a changelog line to be fixed (lib/journal.py)
JOURNAL_REPLY_CATEGORIES = ('comment', 'question', 'finding', 'link')
JOURNAL_NEEDS_CHANGELOG = ('data-error', 'annotation-concern')
JOURNAL_ACTIONABLE = ('data-error', 'annotation-concern', 'data-request')
JOURNAL_PAGE_SIZE = 50
templates.env.globals['journal_category_labels'] = JOURNAL_CATEGORY_LABELS
templates.env.globals['journal_link_type_labels'] = JOURNAL_LINK_TYPE_LABELS
templates.env.globals['journal_reply_categories'] = JOURNAL_REPLY_CATEGORIES
templates.env.globals['journal_needs_changelog'] = JOURNAL_NEEDS_CHANGELOG


def _journal_api(request: Request, path: str) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """GET a journal route as the visitor: (payload, None) or (None, HTTP status; 0 when the API is unreachable)."""
    try:
        return _api_get_as_user(request, _api_url(request), path) or {}, None
    except requests.HTTPError as exc:
        response = getattr(exc, 'response', None)
        return None, (response.status_code if response is not None else 404)
    except Exception:
        return None, 0


def _journal_status(request: Request) -> Optional[Dict[str, Any]]:
    """``GET /journal/status`` when the journal is on and takes notes (a site with a login), else None."""
    status, _error = _journal_api(request, '/journal/status')
    if not status or not status.get('enabled') or not status.get('notes'):
        return None
    return status


def _version_key(value: Any) -> Optional[Tuple[int, ...]]:
    """(1, 2, 0) for '1.2.0' or 'v1.2'; None for a version that is not dotted numbers."""
    match = re.fullmatch(r'v?(\d+(?:\.\d+)*)', str(value or '').strip())
    return tuple(int(part) for part in match.group(1).split('.')) if match else None


def _journal_version_older(entry_version: Any, current_version: Any) -> bool:
    """True when an entry was written about a dataset version older than the current one."""
    if not entry_version or not current_version or str(entry_version) == str(current_version):
        return False
    entry_key, current_key = _version_key(entry_version), _version_key(current_version)
    if entry_key is None or current_key is None:
        return True    # different, not comparable: flag it so the reader checks
    width = max(len(entry_key), len(current_key))
    return entry_key + (0,) * (width - len(entry_key)) < current_key + (0,) * (width - len(current_key))


def _journal_when(stamp: Any) -> str:
    """'2026-10-30 14:05' from an ISO time (UTC as stored)."""
    text = str(stamp or '')
    return text[:16].replace('T', ' ') if len(text) >= 16 else text


def _journal_target_url(target_type: str, target_id: str) -> Optional[str]:
    """The web page of a journal target, None when it has none."""
    target_id = str(target_id or '')
    if target_type == 'dataset' and '/' in target_id:
        group, file_id = target_id.split('/', 1)
        return f"/browse/{url_quote(group, safe='')}/{url_quote(file_id, safe='')}#journal"
    if target_type == 'collection' and target_id:
        return f"/browse/{url_quote(target_id, safe='')}"
    if target_type == 'artefact' and target_id.count('/') == 2:
        return '/artefacts/' + '/'.join(url_quote(part, safe='') for part in target_id.split('@')[0].split('/'))
    if target_type == 'geneset' and target_id.count('/') == 2:
        return '/genesets/' + '/'.join(url_quote(part, safe='') for part in target_id.split('/'))
    if target_type == 'facet' and target_id and _ui()['facets']:
        return f"/facets/{url_quote(target_id, safe='')}"
    return None


def _journal_entry_view(entry: Dict[str, Any], current_version: Optional[str]) -> Dict[str, Any]:
    """One journal entry made safe and ready for _journal.html (replies nested, same shape)."""
    links = []
    for link in entry.get('links') or []:
        if not isinstance(link, dict):
            continue
        href = safe_markdown.safe_href(str(link.get('url') or ''))
        if not href or not href.lower().startswith(('http://', 'https://')):
            continue
        link_type = str(link.get('type') or 'other')
        links.append({'href': href, 'label': safe_markdown.plain(link.get('label'), 200) or href,
                      'type': link_type, 'type_label': JOURNAL_LINK_TYPE_LABELS.get(link_type, link_type)})
    refs_raw = entry.get('refs') if isinstance(entry.get('refs'), dict) else {}
    refs = []
    for key, label in JOURNAL_REF_LABELS:
        value = refs_raw.get(key)
        if value in (None, '', []):
            continue
        if key == 'genes' and isinstance(value, list):
            refs.append({'key': key, 'label': label, 'genes': [str(gene)[:60] for gene in value[:100]]})
        elif key == 'gene':
            refs.append({'key': key, 'label': label, 'genes': [str(value)[:60]]})
        else:
            refs.append({'key': key, 'label': label, 'value': str(value)[:2000]})
    category = str(entry.get('category') or '')
    about = entry.get('about') if isinstance(entry.get('about'), dict) else None
    version = entry.get('dataset_version')
    status = entry.get('status')
    return {
        'id': entry.get('id'), 'kind': entry.get('kind'), 'is_event': entry.get('kind') == 'event',
        'category': category, 'category_label': JOURNAL_CATEGORY_LABELS.get(category, category.replace('-', ' ')),
        'author': str(entry.get('author') or ''), 'when': _journal_when(entry.get('created')),
        'created': entry.get('created'), 'edited': _journal_when(entry.get('edited')) if entry.get('edited') else None,
        'body_html': safe_markdown.render(entry.get('body')), 'links': links, 'refs': refs,
        'version': version, 'version_older': _journal_version_older(version, current_version),
        'actionable': category in JOURNAL_ACTIONABLE and not entry.get('parent_id'),
        'needs_changelog': category in JOURNAL_NEEDS_CHANGELOG,
        'status': status, 'status_label': JOURNAL_STATUS_LABELS.get(status or '', status),
        'status_by': entry.get('status_by'), 'status_when': _journal_when(entry.get('status_at')),
        'status_note': entry.get('status_note'), 'fixed_in_version': entry.get('fixed_in_version'),
        'changelog_ref': entry.get('changelog_ref'),
        'about_url': _journal_target_url(about.get('type'), about.get('id')) if about else None,
        'about_id': about.get('id') if about else None,
        'hidden': bool(entry.get('hidden')), 'hidden_by': entry.get('hidden_by'),
        'hidden_when': _journal_when(entry.get('hidden_at')), 'hidden_reason': entry.get('hidden_reason'),
        'may_edit': bool(entry.get('may_edit')),
        'target_type': entry.get('target_type'), 'target_id': entry.get('target_id'),
        'target_url': _journal_target_url(str(entry.get('target_type') or ''), str(entry.get('target_id') or '')),
        # what the edit form starts from (the page script reads it as JSON, never as HTML)
        'raw': {'body': entry.get('body') or '', 'links': [link for link in entry.get('links') or []
                                                           if isinstance(link, dict) and str(link.get('url') or '')
                                                           .lower().startswith(('http://', 'https://'))],
                'refs': refs_raw},
        'replies': [_journal_entry_view(reply, current_version) for reply in entry.get('replies') or []
                    if isinstance(reply, dict)],
    }


def _journal_csv_param(value: Optional[str], allowed: Any) -> str:
    """A comma list of allowed words only (the filters are passed on to the API)."""
    words = [word.strip().lower() for word in str(value or '').split(',') if word.strip()]
    return ','.join(word for word in words if word in allowed)


@router.get("/journal/list", response_class=HTMLResponse)
def journal_list_fragment(request: Request, db_id: str, category: Optional[str] = None,
                                kind: Optional[str] = None, status: Optional[str] = None,
                                before_id: Optional[int] = None, v: Optional[str] = None):
    """The entries of one dataset's journal as an HTML fragment for the Journal tab (preview view ``journal``)."""
    params: Dict[str, Any] = {'limit': JOURNAL_PAGE_SIZE}
    category = _journal_csv_param(category, JOURNAL_CATEGORY_LABELS)
    status = _journal_csv_param(status, JOURNAL_STATUS_LABELS)
    if category:
        params['category'] = category
    if status:
        params['status'] = status
    if kind in ('note', 'event'):
        params['kind'] = kind
    if before_id:
        params['before_id'] = int(before_id)
    if db_id.count('/') != 1 or not all(db_id.split('/')):
        return HTMLResponse('<p class="muted">No journal for this dataset.</p>', status_code=404)
    db_path = '/'.join(url_quote(part, safe='') for part in db_id.split('/'))
    payload, error = _journal_api(request, f"/databases/{db_path}/journal?{urlencode(params)}")
    journal_status = _journal_status(request) or {}
    downloads = None
    if payload is not None and not before_id:
        downloads, _dl_error = _journal_api(request, f"/databases/{db_path}/journal/downloads?limit=200")
    names_visible = bool((downloads or {}).get('names_visible'))
    entries = [_journal_entry_view(entry, v) for entry in (payload or {}).get('entries') or []
               if isinstance(entry, dict)]
    return templates.TemplateResponse(request, "_journal.html", {
        "error": error, "entries": entries, "append": bool(before_id),
        # raw note fields by entry id, for the edit form (read by the page script as JSON)
        "raw_map": {str(item['id']): item['raw'] for entry in entries for item in [entry] + entry['replies']},
        "next_before_id": (payload or {}).get('next_before_id'),
        "downloads": (payload or {}).get('downloads') if not before_id else None,
        "download_rows": (downloads or {}).get('rows') or [] if names_visible else [],
        "names_visible": names_visible,
        "retention_days": (downloads or {}).get('retention_days') or journal_status.get('download_retention_days'),
        # set a status: the list's may_set_status (admins, triage groups, the dataset's owner); APIs before it
        # existed: journal/status rights or names_visible (true only for admins and the owner)
        "may_status": bool((payload or {})['may_set_status']) if 'may_set_status' in (payload or {}) else
        bool(journal_status.get('may_triage') or journal_status.get('is_admin') or names_visible),
        "is_admin": bool(journal_status.get('is_admin')),
        "signed_in": bool(journal_status.get('signed_in')),
        "statuses": journal_status.get('statuses') or list(JOURNAL_STATUS_LABELS),
        "filtered": bool(category or status or kind in ('note', 'event')),
        "current_version": v,
    }, status_code=200 if error is None else (error or 502))


@router.get("/journal/open", response_class=HTMLResponse)
def journal_open_view(request: Request, category: Optional[str] = None, target_type: Optional[str] = None):
    """Open and acknowledged reports across the site (preview view ``journal-open``)."""
    journal_status = _journal_status(request)
    if journal_status is None:
        return _error_page(request, "The journal is not available on this site", 404,
                           hint="It needs a site where you sign in.")
    category = _journal_csv_param(category, JOURNAL_ACTIONABLE)
    params: Dict[str, Any] = {'limit': 500}
    if category:
        params['category'] = category
    if target_type in ('dataset', 'collection', 'geneset', 'facet', 'artefact'):
        params['target_type'] = target_type
    payload, error = _journal_api(request, f"/journal/open?{urlencode(params)}")
    # dataset titles and current versions (autoescaped in the template), for the datasets the visitor sees
    titles: Dict[str, str] = {}
    versions: Dict[str, str] = {}
    try:
        for db in _all_databases(_api_url(request)):
            key = db.get('id') or db.get('db_id')
            if key:
                titles[key] = str(db.get('title') or key)[:300]
                versions[key] = str(db.get('version') or '')
    except Exception:
        pass
    issues = []
    for item in (payload or {}).get('issues') or []:
        if not isinstance(item, dict):
            continue
        current = versions.get(str(item.get('target_id'))) if item.get('target_type') == 'dataset' else None
        view = _journal_entry_view(item, current or None)
        target_id = str(item.get('target_id') or '')
        view['target_label'] = titles.get(target_id, target_id) if item.get('target_type') == 'dataset' else target_id
        issues.append(view)
    counts = (payload or {}).get('counts') or {}
    return templates.TemplateResponse(request, "journal_open.html", {
        "error": error, "issues": issues, "counts": counts, "category": category,
        "target_type": params.get('target_type'),
        "categories": [(key, JOURNAL_CATEGORY_LABELS[key]) for key in JOURNAL_ACTIONABLE],
        "signed_in": bool(journal_status.get('signed_in')),
    }, status_code=200 if error is None else error or 502)


@router.get("/browse/{browse_id}", response_class=HTMLResponse)
def folder_view(request: Request, browse_id: str):
    group_id = _path_param(browse_id)

    try:
        datasets, description_html, collection_meta = get_collection_datasets(_api_url(request), group_id)
    except Exception as error:
        print(f"API error: {error}")
        datasets, description_html, collection_meta = [], None, {'pills': [], 'var_fields': []}

    if not datasets:
        return _analysis_collection_view(request, group_id)

    # Friendly group name. Falls through index.md `title` (curator override)
    # → `group` (folder name) → the short group_id when neither is set.
    friendly_group = None
    try:
        all_dbs = _all_databases(_api_url(request))
        for db in all_dbs:
            if (db.get('group_id') or db['id'].split('/')[0]) == group_id:
                coll = db.get('collection') or {}
                friendly_group = (
                    (coll.get('title') or '').strip()
                    or coll.get('group')
                )
                if friendly_group:
                    break
    except Exception:
        pass

    # Group-level static downloads (data/h5adstore/{group}/static/). Empty list
    # → the Downloads section is hidden on the folder page entirely.
    static_files = _group_static_files(group_id, request.app.state.api_url)

    return templates.TemplateResponse(request, "folder.html", {
        "folder_name": friendly_group or group_id,
        "folder_browse_id": group_id,
        "group_id": group_id,
        "description_html": description_html,
        "datasets": datasets,
        "collection_pills": collection_meta['pills'],
        "var_fields": collection_meta['var_fields'],
        "collection_status": collection_meta.get('status'),
        "is_admin": _is_admin(request),
        "static_files": static_files,
        "papers": _collection_papers(_api_url(request), group_id,
                                     [d['file_id'] for d in datasets if d.get('file_id')]),
        "artefacts": _artefact_rows(request, group_id=group_id),
        "analysis": False,
    })


def _analysis_collection_view(request: Request, group_id: str):
    """A collection without datasets (``collection_kind: analysis``, REST 2.47): its description and
    artefacts. Its index.md is written from a depositor's collection deposit, so the description goes through
    safe_markdown. Anything else without datasets stays a 404."""
    try:
        group = _api_get_as_user(request, _api_url(request), f"/groups/{url_quote(group_id)}") or {}
    except Exception:
        group = {}
    if group.get('collection_kind') != 'analysis':
        return _error_page(request, f"Collection '{group_id}' not found", 404)
    body = (group.get('description') or '').strip()
    lines = body.split('\n')
    if lines and lines[0].lstrip().startswith('# '):
        body = '\n'.join(lines[1:]).strip()
    authors = group.get('authors') or []
    return templates.TemplateResponse(request, "folder.html", {
        "folder_name": safe_markdown.plain(group.get('title')) or group.get('group') or group_id,
        "folder_browse_id": group_id,
        "group_id": group_id,
        "description_html": safe_markdown.render(body) or None,
        "datasets": [],
        "collection_pills": [],
        "var_fields": [],
        "is_admin": _is_admin(request),
        "static_files": [],
        "papers": [],
        "artefacts": _artefact_rows(request, group_id=group_id),
        "analysis": True,
        "analysis_authors": [safe_markdown.plain(str(a), 80) for a in (authors if isinstance(authors, list) else [authors])],
        "analysis_year": group.get('year'),
        "analysis_internal": group.get('access') != 'public',
    })


def _collection_visible(request: Request, group_key: str) -> bool:
    """True when the API lists at least one dataset of the collection for this
    visitor (an anonymous visitor does not see access=internal datasets, so a
    collection of internal datasets keeps its static files too)."""
    try:
        for db in _all_databases(_api_url(request)):
            collection = db.get('collection') or {}
            if group_key in (db.get('group_id'), db['id'].split('/')[0], collection.get('group'),
                             collection.get('group_id')):
                return True
    except Exception:
        return False
    return False


@router.get("/browse/{browse_id}/static/{filename}")
def group_static_download(request: Request, browse_id: str, filename: str):
    """Serve a file from ``data/h5adstore/{group}/static/`` as a download.

    Safety: ``browse_id`` goes into API paths and passes ``_path_param``. ``filename`` never does,
    so it gets file-name rules instead (GitLab #72): ``#``, ``%`` and spaces are fine (the
    collection page lists such files), but an empty name, ``.``, ``..``, ``/``, backslash, control
    characters, hidden names and the sitewide hidden-download filter are refused. It is not
    unquoted again. The file must actually live under the resolved static directory."""
    from fastapi import HTTPException
    group_id = _path_param(browse_id)
    name = filename
    if (not name or name in ('.', '..') or '/' in name or '\\' in name or _CONTROL_CHARS.search(name)
            or name.startswith('.') or _is_download_hidden(name)):
        raise HTTPException(status_code=404, detail="not found")
    resolved = _resolve_static_dir(group_id, request.app.state.api_url)
    if resolved is None or not _collection_visible(request, group_id):
        raise HTTPException(status_code=404, detail="not found")
    static_dir = resolved.resolve()
    try:
        target = (static_dir / name).resolve()
    except OSError:
        raise HTTPException(status_code=404, detail="not found")
    # containment check — the resolved path must sit inside static_dir
    try:
        target.relative_to(static_dir)
    except ValueError:
        raise HTTPException(status_code=404, detail="not found")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(target, filename=name)


@router.get("/admin/edit/{browse_id}", response_class=HTMLResponse)
def edit_collection_view(request: Request, browse_id: str):
    """Admin-only editor for a collection's index.md (frontmatter + markdown
    body). Loads/saves via ant-serve's /collections/{group}/source endpoint,
    which writes to disk. The /admin/* path is also gated at the proxy."""
    group_id = _path_param(browse_id)
    if not _is_admin(request):
        return _error_page(request, "Not authorized — admin only.", 403)
    # Datasets in this collection → options for the default_dataset dropdown
    # (value = file_id, the collection-relative id, e.g. "AQB").
    dataset_opts = []
    try:
        for db in _all_databases(_api_url(request)):
            gid = db.get('group_id') or db.get('id', '').split('/')[0]
            if gid != group_id:
                continue
            file_id = db.get('file_id') or db.get('id', '').split('/')[-1]
            title = db.get('title') or db.get('name')
            dataset_opts.append({'value': file_id, 'label': file_id + (f' — {title}' if title else '')})
    except Exception:
        pass
    dataset_opts.sort(key=lambda d: d['value'])
    return templates.TemplateResponse(request, "edit_collection.html", {
        "group_id": group_id,
        "datasets": dataset_opts,
    })


# The editors' preview (GitLab #95): the markdown body rendered by the same code as the published dataset and
# collection pages (_store_markdown, then the plot thumbnails), so the preview equals the page. Admins only, like
# the editors; renders, never writes.
MARKDOWN_PREVIEW_MAX_CHARS = 200_000


@router.post("/admin/markdown-preview", include_in_schema=False)
def markdown_preview(request: Request, payload: Dict[str, Any] = Body(...)):
    if not _is_admin(request):
        return JSONResponse({'error': 'forbidden', 'message': 'Not authorized, admin only.'}, status_code=403)
    text = payload.get('markdown')
    if not isinstance(text, str):
        return JSONResponse({'error': 'bad_request', 'message': 'markdown must be a string'}, status_code=400)
    if len(text) > MARKDOWN_PREVIEW_MAX_CHARS:
        return JSONResponse({'error': 'too_large',
                             'message': f'more than {MARKDOWN_PREVIEW_MAX_CHARS:,} characters'}, status_code=413)
    db_id = payload.get('db_id')
    html_text = _expand_plot_thumbnails(_store_markdown(text), default_db=db_id if isinstance(db_id, str) and db_id
                                        else None)
    return JSONResponse({'html': html_text or ''}, headers={'Cache-Control': 'no-store'})


# ── plot UI routes ─────────────────────────────────────────────────────────────
#
# Registered BEFORE dataset_view because dataset_view uses {dataset_browse_id:path}
# which would otherwise greedy-match "TSO/plot/scatter" as the dataset id.

_PLOT_GEOMS_UI = {
    'scatter':   {'label': 'Scatter (embedding or XY)', 'icon': '🗺',
                  'needs': {'embedding_or_xy': True, 'color': 'any'},
                  'group': 'spatial'},
    'hexbin':    {'label': 'Hexbin (embedding or XY)', 'icon': '⬣',
                  'needs': {'embedding_or_xy': True, 'color': 'any'},
                  'group': 'spatial'},
    'violin':    {'label': 'Violin',           'icon': '🎻',
                  'needs': {'x': 'categorical', 'y': 'gene_or_num'},
                  'group': 'grouped'},
    'box':       {'label': 'Boxplot',          'icon': '📦',
                  'needs': {'x': 'categorical', 'y': 'gene_or_num'},
                  'group': 'grouped'},
    'bar':       {'label': 'Bar (mean ± CI)',  'icon': '📊',
                  'needs': {'x': 'categorical', 'y': 'gene_or_num_or_count'},
                  'group': 'grouped'},
    'histogram': {'label': 'Histogram',        'icon': '📈',
                  'needs': {'x': 'gene_or_num', 'color': 'categorical'},
                  'group': 'distribution'},
    'ecdf':      {'label': 'ECDF',             'icon': '📉',
                  'needs': {'x': 'gene_or_num', 'color': 'categorical'},
                  'group': 'distribution'},
    'kde':       {'label': 'KDE density',      'icon': '🌊',
                  'needs': {'x': 'gene_or_num', 'color': 'categorical'},
                  'group': 'distribution'},
    'kde2d':     {'label': 'KDE density (2D)', 'icon': '🗻',
                  'needs': {'x': 'gene_or_num', 'y': 'gene_or_num'},
                  'group': 'distribution'},
    'heatmap':   {'label': 'Heatmap',          'icon': '🔥',
                  'needs': {'y': 'categorical', 'x_genes': True},
                  'group': 'matrix'},
    'rolling':   {'label': 'Rolling-mean trajectory', 'icon': '〰',
                  'needs': {'x': 'gene_or_num', 'y': 'gene_or_num',
                            'color': 'categorical'},
                  'group': 'trajectory'},
    # ── DE-driven geoms (REST API 2.3) — need differential-expression data
    #    ingested for the dataset.  volcano/ma take a (study, term, contrast)
    #    triple; forest takes a gene and plots it across contrasts.
    'volcano':   {'label': 'Volcano (DE)', 'icon': '🌋',
                  'needs': {'de': 'study_term_contrast'},
                  'group': 'de'},
    'ma':        {'label': 'MA (DE)', 'icon': '📐',
                  'needs': {'de': 'study_term_contrast'},
                  'group': 'de'},
    'forest':    {'label': 'Forest (gene × contrasts)', 'icon': '🌲',
                  'needs': {'de': 'gene'},
                  'group': 'de'},
    'de_heatmap': {'label': 'DE heatmap (contrasts × genes)', 'icon': '▦',
                   'needs': {'de': 'study_term'},
                   'group': 'de'},
    'de_quadrant': {'label': 'DE quadrant (A vs B)', 'icon': '🎯',
                    'needs': {'de': 'two_contrasts'},
                    'group': 'de'},
}

# Display order for the viz row on the dataset page (group + label).
_PLOT_GEOM_GROUPS = (
    ('spatial',      'spatial'),       # scatter, hexbin
    ('grouped',      'per category'),  # violin, box, bar
    ('distribution', 'distribution'),  # histogram, ecdf, kde
    ('matrix',       'matrix'),        # heatmap
)


@router.get("/datasets")
def datasets_redirect():
    """The nav label is "datasets": the collection list lives at /collections."""
    return RedirectResponse("/collections", status_code=307)


@router.get("/browse/{folder_browse_id}/{dataset_browse_id}/plot/donor", response_class=HTMLResponse, dependencies=[Depends(_require_ui('facets'))])
def donor_plot_view(request: Request, folder_browse_id: str, dataset_browse_id: str):
    """Per donor plot page of one gene or gene set for one facet and cell type of this dataset (the values the facet test
    used), built on the plot page shell. The image comes from ``/api/facets/{facet}/donor-plot.{fmt}`` with ``db_id``.

    Query: ``facet``, ``cell_type`` and ``gene``, or ``module`` (``Study/Experiment/name``) with ``method`` and ``source``.
    Registered before ``plot_view`` so 'donor' is not read as a geom.
    """
    group_id = _path_param(folder_browse_id)
    file_id = _path_param(dataset_browse_id)
    db_id = f"{group_id}/{file_id}"
    api_url = _api_url(request)
    params = request.query_params
    facet = params.get('facet') or ''
    cell_type = params.get('cell_type') or ''
    gene = params.get('gene') or ''
    module = params.get('module') or ''
    try:
        db = _api_get(api_url, f'/databases/{db_id}/info')
    except Exception as error:
        print(f"API error: {error}")
        return _error_page(request, f"Dataset '{db_id}' not found", 404)
    collection = db.get('collection') or {}
    caveats = _shown_caveats(db.get('caveats'))   # ui.caveats: all, serious or none
    subject = gene or module.rpartition('/')[2] or ''
    query = {'cell_type': cell_type, 'db_id': db_id}
    if gene:
        query['gene'] = gene
    elif module:
        query.update({'module': module, 'method': params.get('method') or '', 'source': params.get('source') or ''})
    return templates.TemplateResponse(request, "donor_plot.html", {
        "folder_name": (collection.get('title') or '').strip() or collection.get('group') or group_id,
        "folder_browse_id": group_id, "group_id": group_id, "file_id": file_id, "db_id": db_id,
        "dataset_name": db.get('title') or file_id, "is_secondary": bool(db.get('is_secondary')),
        "caveats": caveats, "caveats_summary": _summarize_caveats(caveats),
        "facet": facet, "facet_label": _FACET_TEST_LABELS.get(facet, facet.replace('_', ' ')), "cell_type": cell_type,
        "gene": gene, "module": module, "subject": subject, "method": params.get('method') or '',
        "source": params.get('source') or '', "valid": bool(facet and cell_type and (gene or module)),
        "api_query": urlencode({k: v for k, v in query.items() if v}),
        "back_hash": 'facet-gs' if module else 'facet-gene',
    })


@router.get("/browse/{folder_browse_id}/{dataset_browse_id}/plot/{geom}",
            response_class=HTMLResponse)
def plot_view(request: Request, folder_browse_id: str,
                    dataset_browse_id: str, geom: str):
    """Render the interactive plot form for one geom on one dataset."""
    if geom not in _PLOT_GEOMS_UI:
        return _error_page(request, f"There is no plot type '{geom}'.", 404,
                           hint='Open the dataset and pick a plot from its visualize menu.',
                           back=(f"/browse/{folder_browse_id}/{dataset_browse_id}", 'back to the dataset'))

    group_id = _path_param(folder_browse_id)
    file_id = _path_param(dataset_browse_id)
    db_id = f"{group_id}/{file_id}"
    api_url = _api_url(request)

    try:
        db = _api_get(api_url, f'/databases/{db_id}/info')
    except Exception as error:
        print(f"API error: {error}")
        return _error_page(request, f"Dataset '{db_id}' not found", 404)

    collection = db.get('collection') or {}
    # Collection display name. index.md `title` (curator override) beats the
    # folder name; both fall through to the short group_id.
    friendly_group = (
        (collection.get('title') or '').strip()
        or collection.get('group')
        or group_id
    )
    dataset_title = db.get('title') or file_id

    # Fetch the dataset's DE study list (best-effort). Used two ways:
    #   • seeds the study→term→contrast pickers for DE geoms, and
    #   • gates the geom-switcher so volcano/ma/forest are only offered when
    #     the dataset actually has DE data (has_de).
    de_studies: List[Dict] = []
    try:
        de_studies = _api_get(api_url, f'/databases/{db_id}/de').get('studies', [])
    except Exception as error:
        print(f"DE study fetch error: {error}")
    has_de = bool(de_studies)

    obs = db.get('obs') or {}
    # top_* defaults come from the .md and were curated by `ant-suggest-tops`.
    # Fall back to empty lists so the template never crashes on null.
    top_genes = db.get('top_genes') or []
    top_cat   = db.get('top_cat')   or []
    top_num   = db.get('top_num')   or []

    # Caveats banner (task #254) — surface the SAME warning list that
    # dataset.html shows, above the plot preview. A caveat like SP4/MPF's
    # astro-doublets applies directly to the plot the user is about to look
    # at; hiding it on the dataset overview page is dangerous.
    caveats = _shown_caveats(db.get('caveats'))   # ui.caveats: all, serious or none
    caveats_summary = _summarize_caveats(caveats)
    plot_meta = {
        'embeddings':  sorted(list((db.get('embeddings') or {}).keys())),
        'layers':      sorted(list((db.get('layers') or {}).keys())),
        'cat_fields':  sorted(obs.get('categorical') or []),
        'num_fields':  sorted(obs.get('numerical') or []),
        'default_layer': db.get('default_layer') or 'X',
        # Curated defaults — drive the plot form's pre-population.
        'top_genes':   top_genes,
        'top_cat':     top_cat,
        'top_num':     top_num,
        # DE study list (empty unless this is a DE geom) — seeds the
        # study→term→contrast cascade in plot.html.
        'de_studies':  de_studies,
    }

    return templates.TemplateResponse(request, "plot.html", {
        "folder_name":      friendly_group,
        "folder_browse_id": group_id,
        "group_id":         group_id,
        "file_id":          file_id,
        "dataset_name":     dataset_title,
        "db_id":            db_id,
        "is_secondary":     bool(db.get('is_secondary')),
        "geom":             geom,
        "geom_label":       _PLOT_GEOMS_UI[geom]['label'],
        "geom_icon":        _PLOT_GEOMS_UI[geom]['icon'],
        "geom_needs":       _PLOT_GEOMS_UI[geom]['needs'],
        "plot_meta":        plot_meta,
        "all_geoms":        _PLOT_GEOMS_UI,
        # gates DE geoms in the switcher — only shown when the dataset has DE.
        "has_de":           has_de,
        # caveats surfaced ABOVE the plot preview (task #254). Same format
        # dataset.html renders, reduced summary for the header accent.
        "caveats":          caveats,
        "caveats_summary":  caveats_summary,
        "api_url":          "/api",
    })


# ── DE study browser ─────────────────────────────────────────────────────────
# Registered BEFORE dataset_view (same reason as plot_view): the {dataset:path}
# catch-all would otherwise swallow "<file>/de/<study>".

@router.get("/browse/{folder_browse_id}/{dataset_browse_id}/de/{study}",
            response_class=HTMLResponse)
def de_study_view(request: Request, folder_browse_id: str,
                        dataset_browse_id: str, study: str):
    """Per-study DE explorer: term → contrast tree + a sortable/filterable gene
    table.  All the term/contrast/gene fetching happens client-side against the
    /de/{study}/… endpoints; this handler just resolves the study metadata and
    the breadcrumb context."""
    group_id = _path_param(folder_browse_id)
    file_id = _path_param(dataset_browse_id)
    study_id = _path_param(study)
    db_id = f"{group_id}/{file_id}"
    api_url = _api_url(request)

    try:
        study_meta = _api_get(api_url, f'/databases/{db_id}/de/{study_id}')
    except Exception as error:
        print(f"API error: {error}")
        return _error_page(request, f"DE study '{study_id}' not found on {db_id}", 404)

    # Breadcrumb names (best-effort).
    friendly_group, dataset_title = group_id, file_id
    is_secondary = False
    try:
        info = _api_get(api_url, f'/databases/{db_id}/info')
        coll = info.get('collection') or {}
        friendly_group = (
            (coll.get('title') or '').strip()
            or coll.get('group')
            or group_id
        )
        dataset_title = info.get('title') or file_id
        is_secondary = bool(info.get('is_secondary'))
    except Exception:
        pass

    return templates.TemplateResponse(request, "de_browser.html", {
        "folder_name":      friendly_group,
        "folder_browse_id": group_id,
        "group_id":         group_id,
        "file_id":          file_id,
        "dataset_name":     dataset_title,
        "db_id":            db_id,
        "study_id":         study_id,
        "study":            study_meta,
        "api_url":          "/api",
        "is_secondary":     is_secondary,
    })


_ANNOTATION_LABELS: Dict[str, str] = {}


def _annotation_label(column: str) -> str:
    """Human label of a standard ``ant_*`` cell annotation column ('ant_apoe4_carrier' -> 'APOE e4 carrier'),
    from the tag vocabulary (lib/obscol_tags_vocab.yaml); the reading view shows it instead of the stored name."""
    if not _ANNOTATION_LABELS:
        _ANNOTATION_LABELS.update(catalog_search.vocabulary_labels())
    return catalog_search.annotation_label(column, _ANNOTATION_LABELS)


templates.env.globals['annotation_label'] = _annotation_label

# Standard columns the reading view leaves out: donor uids are identifiers, not a property of the cells.
_ANNOTATION_READING_SKIP = {'ant_donor_uid'}


def _annotation_columns(obs_columns: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """The standard ``ant_*`` columns of a dataset with their human labels, in label order, for the Data tab."""
    rows = [{'name': col['name'], 'type': col['type'], 'label': _annotation_label(col['name'])}
            for col in obs_columns
            if str(col.get('name', '')).startswith('ant_') and col['name'] not in _ANNOTATION_READING_SKIP]
    return sorted(rows, key=lambda row: row['label'].lower())


@router.get("/browse/{folder_browse_id}/{dataset_browse_id:path}", response_class=HTMLResponse)
def dataset_view(request: Request, folder_browse_id: str, dataset_browse_id: str):
    group_id = _path_param(folder_browse_id)
    file_id = _path_param(dataset_browse_id)
    db_id = f"{group_id}/{file_id}"
    api_url = _api_url(request)

    try:
        db = _api_get(api_url, f'/databases/{db_id}/info')
    except Exception as error:
        print(f"API error: {error}")
        return _error_page(request, f"Dataset '{db_id}' not found", 404)

    # Differential-expression studies (best-effort — empty if none ingested or
    # the geneset/DE store isn't configured). Drives the DE panel + badge.
    de_studies: List[Dict] = []
    try:
        de_studies = _api_get(api_url, f'/databases/{db_id}/de').get('studies', [])
    except Exception:
        pass
    de_total_contrasts = sum((s.get('n_contrasts') or 0) for s in de_studies)

    layers = list(db.get('layers', {}).keys())
    # Filter out latent-space obsm keys (X_scVI, X_pca, scvi_latents, …) — they
    # scatter to meaningless dense blobs. See _is_visual_embedding above.
    embeddings = [
        name for name in db.get('embeddings', {}).keys() if _is_visual_embedding(name)
    ]
    obs = db.get('obs', {})

    default_embedding = _default_embedding(db)

    # Split numerical obs columns into module-score triples (grouped by
    # (catalog, module) so scanpy/starcat/ucell for the same module collapse
    # to one row with per-method chips) vs everything else.
    score_grouped = _group_module_scores(obs.get('numerical', []) or [])
    module_scores = score_grouped['modules']
    method_counts = score_grouped['method_counts']

    # Group modules by catalog so the Module-scores tab can render one
    # collapsible <details> block per catalog. First catalog opens by default.
    module_scores_by_catalog: List[Dict[str, Any]] = []
    if module_scores:
        by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for mod in module_scores:
            by_cat[mod.get('catalog') or ''].append(mod)
        for cat_name in sorted(by_cat.keys(), key=lambda s: s.lower()):
            module_scores_by_catalog.append({
                'catalog': cat_name or '(uncategorised)',
                'modules': by_cat[cat_name],
                'n':       len(by_cat[cat_name]),
            })

    # Hide auto-generated starCAT columns from the raw obs listings on the
    # dataset page. Numerical starCAT scores (``starcat__<catalog>__<module>``)
    # are already routed into the Module Scores tab by ``_group_module_scores``;
    # the derived categorical flags (``starcat__…_pos`` / ``…_high`` /
    # ``…_Identity_Label``) are pure clutter in the Categorical tab. Keep them
    # out of ``obs_columns`` (which drives both the Numerical and Categorical
    # tables). The data itself is untouched — plot endpoints still accept these
    # column names for users who know them.
    cat_cols_filtered = [
        col for col in obs.get('categorical', []) if not col.startswith(_STARCAT_PREFIX)
    ]
    num_cols_filtered = [
        col for col in score_grouped['non_score_cols'] if not col.startswith(_STARCAT_PREFIX)
    ]
    obs_columns = (
        [{'name': col, 'type': 'num'} for col in num_cols_filtered] +
        [{'name': col, 'type': 'cat'} for col in cat_cols_filtered]
    )

    info = {
        'n_cells': db.get('n_cells'),
        'n_genes': db.get('n_genes'),
        'n_obs_columns': len(obs_columns),
        'layers': layers,
        'obsm_keys': embeddings,
        'file_id': db.get('file_id'),
        'group_id': db.get('group_id'),
        'title': db.get('title'),
        'modified': _modified_ts(db),
        # lineage (API: primary / reanalysis / unresolved, donor group)
        'designation': db.get('designation'),
        'reanalysis_of': _as_list(db.get('reanalysis_of')),
        # QC companion (API 2.47): this dataset holds all cells before filtering of qc_of; qc_companions are the
        # QC companions of this dataset
        'qc_of': db.get('qc_of'),
        'qc_companions': _as_list(db.get('qc_companions')),
        'donor_group': db.get('donor_group'),
        'has_donor_uid': bool(db.get('has_donor_uid')),
        # replicate unit and disease definition (API: unreleased; absent on older servers)
        'replicate_unit': db.get('replicate_unit'),
        'replicate_column': db.get('replicate_column'),
        'replicate_basis': db.get('replicate_basis'),
        'disease_basis': db.get('disease_basis'),
        'facet_scope': db.get('facet_scope'),
        'control_basis': db.get('control_basis'),
    }

    accession = db.get('accession')
    _celltype = db.get('cell_type') or db.get('celltype')
    _top_genes_raw = _as_list(db.get('top_genes'))
    # Gene panel for the Genes tab: prefer dataset's precomputed favourites,
    # else a canonical curated panel keyed on cell type (microglia / astrocyte
    # / neuron). Non-matching cell types get no panel (source='none').
    _panel_genes, _panel_source = _resolve_gene_panel(_top_genes_raw, _celltype)
    _top_genes = _panel_genes                 # legacy alias for the Explore chip
    top_genes_fallback = _panel_source != 'precomputed' and bool(_panel_genes)
    gene_panel = {
        'genes':  _panel_genes,
        'source': _panel_source,
        'label':  {
            'precomputed':          'dataset favourites',
            'microglia_fallback':   'generic microglia markers',
            'astrocyte_fallback':   'generic astrocyte markers',
            'neuron_fallback':      'generic neuron markers',
            'none':                 '',
        }[_panel_source],
    }
    dataset_meta = {
        # Biology
        'organism':        db.get('organism'),
        'tissue':          _as_list(db.get('tissue')),
        'celltype':        _celltype,
        'suspension_type': db.get('suspension_type'),
        'disease':         _as_list(db.get('disease')),
        'condition':       _as_list(db.get('condition')),
        'sex':             db.get('sex'),
        'age':             db.get('age'),
        'strain':          db.get('strain'),
        'technology':      _as_list(db.get('technology')),
        # Provenance + access
        'access':          db.get('access'),
        'source':          db.get('source'),
        'license':         db.get('license'),
        'year':            db.get('year'),
        'contributor':     db.get('contributor'),
        'accession':       accession,
        'accession_url':   _accession_url(str(accession)) if accession else None,
        'doi':             _as_list(db.get('doi')),
        'pmid':            _as_list(db.get('pmid')),
        'link':            _safe_links(db.get('link')),
        # UI hints from .md
        'top_genes':       _top_genes,
        'top_cat':         _as_list(db.get('top_cat')),
        'top_num':         _as_list(db.get('top_num')),
    }

    # Description = the .md body MINUS a leading "# <title>" heading (which just
    # repeats the title). If nothing substantive remains (the common "no real
    # description" case where the body is only the heading), show no description.
    raw_md = db.get('markdown') or ''
    _md_lines = raw_md.lstrip().split('\n')
    _desc_md = ('\n'.join(_md_lines[1:]) if (_md_lines and _md_lines[0].lstrip().startswith('#'))
                else raw_md).strip()
    # Overview tab = the .md `description` key, then the body (one copy when one holds the other). Nothing of it
    # goes to the top of the page: that keeps the title and the one-line essentials only.
    _overview_md = _overview_markdown(db.get('description'), _desc_md)
    markdown_content = _store_markdown(_overview_md) if _overview_md else None
    markdown_content = _expand_plot_thumbnails(markdown_content, default_db=db_id)

    # Context bar — same abbrev maps as landing / folder pages.  Uses single-db
    # summarise so 'mix' never appears (one dataset → one value).  Empty
    # `abbrev` is correctly skipped by the template guards.
    context_bar = {
        'organism':        _summarize_meta_field([db], 'organism',        abbrev_map=_ORGANISM_ABBREV),
        'technology':      _summarize_meta_field([db], 'technology',      abbrev_map=_TECHNOLOGY_ABBREV),
        'celltype':        _summarize_meta_field([db], 'celltype',        abbrev_map=_CELLTYPE_ABBREV),
        'tissue':          _summarize_meta_field([db], 'tissue',          abbrev_map=_TISSUE_ABBREV),
        'disease':         _summarize_meta_field([db], 'disease',         abbrev_map=_DISEASE_ABBREV),
        'suspension_type': _summarize_meta_field([db], 'suspension_type', abbrev_map=_SUSPENSION_ABBREV),
        'access':          _summarize_meta_field([db], 'access',          abbrev_map=_ACCESS_ABBREV),
        'source':          _summarize_meta_field([db], 'source',          abbrev_map=_SOURCE_ABBREV),
        'year':            db.get('year'),
    }
    # Counts follow the filtered lists: starcat__* columns are hidden from
    # the raw obs tabs, so they don't contribute to the tab-bar badges either.
    n_cat = len(cat_cols_filtered)
    # n_num = the plain (non-score) numerical columns shown in the Numerical
    # tab; module-score columns get their own "Module scores" tab now.
    n_num = len(num_cols_filtered)
    n_modules = len(module_scores)

    layer_stats = db.get('layer_stats') or {}
    # layer_stats holds the union of every layer in the h5ad (machine computed).
    # A curator can hide layers via layers_include on the .md, and ant-serve's
    # /info endpoint already scopes db['layers'] to those. Mirror that filter
    # here so hidden layers do not leak into the Layers card stats table.
    _served_layers = db.get('layers') or {}
    layer_stats_rows = [
        {
            'name':      name,
            'dtype':     stats.get('dtype', ''),
            'min':       format_number(stats['min_value'])     if stats.get('min_value')    is not None else '',
            'min_nz':    format_number(stats['min_nonzero'])   if stats.get('min_nonzero')  is not None else '',
            'max':       format_number(stats['max_value'])     if stats.get('max_value')    is not None else '',
            'median':    format_number(stats['median'])        if stats.get('median')       is not None else '',
            'q90':       format_number(stats['q90'])           if stats.get('q90')          is not None else '',
            'pct_zeros': format_number(stats['pct_zeros'])     if stats.get('pct_zeros')    is not None else '',
        }
        for name, stats in layer_stats.items()
        if name in _served_layers
    ]

    collection = db.get('collection') or {}
    # Folder name (never overridden). Feeds the id-strip `data_project`
    # label so admins can copy-paste the real folder path.
    group_folder_name = collection.get('group') or group_id
    # Display name for the breadcrumb. index.md `title` overrides when set.
    friendly_group = (
        (collection.get('title') or '').strip()
        or group_folder_name
    )
    dataset_title = db.get('title') or file_id

    # Known caveats (REST /info `caveats: []`) — surfaced as a warning card
    # near the top of the dataset page. The Python side reduces to a max
    # severity so the card's accent colour follows the highest-level entry
    # (cleaner than doing a max-reduce in Jinja).
    caveats = _shown_caveats(db.get('caveats'))   # ui.caveats: all, serious or none
    caveats_summary = _summarize_caveats(caveats)

    # Unified access + publication-status icon (shape=access, colour=pub).
    # publication_status is a collection-level index.md field ant-serve doesn't
    # yet expose — read straight from disk (cached).
    group_folder = (db.get('collection') or {}).get('group') or group_id
    pub_status = _publication_status_for_group(group_folder)
    pub_icon = _access_pub_icon(db.get('access'), pub_status)

    # Facet projection (ant_* columns: source column, mapping kind, value
    # translation). Best-effort: an older ant-serve without the endpoint
    # just hides the card.
    dataset_facets: List[Dict[str, Any]] = []
    facets_on = _ui()['facets']     # ui.facets false: no facet tab group, no facet calls to the API
    try:
        if facets_on:
            dataset_facets = _api_get_as_user(request, api_url, f'/databases/{db_id}/facets').get('facets') or []
    except Exception:
        dataset_facets = []
    # Facets outside the configured visible list (facets_visible) are not
    # shown for now; ant-serve flags them, they stay in the data and the API.
    # They are not dropped: the Facets tab lists them under "Not analysed yet".
    dataset_facets_other = [f for f in dataset_facets if f.get('hidden_by_config')]
    dataset_facets = [f for f in dataset_facets if not f.get('hidden_by_config')]

    facet_tests = _dataset_facet_tests(api_url, db_id) if facets_on else None
    observed_columns = db.get('obs') if isinstance(db.get('obs'), dict) else {}
    tissue_detail = {
        'specific': _flatten_annotation_field(db.get('tissue')),
        'column': 'tissue_uberon' in (observed_columns.get('categorical') or []),
    }
    return templates.TemplateResponse(request, "dataset.html", {
        "tissue_detail": tissue_detail,
        "dataset_facets": dataset_facets,
        "dataset_facets_other": dataset_facets_other,
        "n_facets_total": sum(1 for f in dataset_facets + dataset_facets_other if f.get('live', True)),
        # the Facet label panel lists tested / present but not tested / structural; the badge counts what is listed
        "facet_groups": _facet_groups(dataset_facets + dataset_facets_other, facet_tests),
        # an excluded dataset (spatial, proteomics, metacells, mouse) keeps the tab to say why it has no facet analysis
        "show_facets_tab": bool(dataset_facets or dataset_facets_other or (facet_tests or {}).get('excluded')),
        "folder_name": friendly_group,
        "folder_browse_id": group_id,
        "group_id": group_id,
        "data_project": group_folder_name,       # collection folder name (e.g. Sierksma2025)
        "basename": db.get('basename'),           # .md filename stem (from API when available)
        "dataset_name": dataset_title,
        "file_id": file_id,
        "db_id": db_id,
        # is_secondary marker (surfaced next to the title + h1 gets the
        # `.secondary-dataset` mute-class). Defaults to False so a rescan-
        # lagging API still renders.
        "is_secondary": bool(db.get('is_secondary')),
        # Dataset version (semver) and last-updated date, shown small and grey.
        "dataset_version": str(db.get('version')).strip() if db.get('version') else None,
        "dataset_updated": str(db.get('updated'))[:10] if db.get('updated') else None,
        "info": info,
        "markdown_content": markdown_content,
        "obs_columns": obs_columns,
        "annotation_columns": _annotation_columns(obs_columns),
        "default_embedding": default_embedding,
        "gene_panel": gene_panel,
        "layer_stats_rows": layer_stats_rows,
        "dataset_meta": dataset_meta,
        "context_bar": context_bar,
        "n_cat_cols": n_cat,
        "n_num_cols": n_num,
        "categorical_plot_max_distinct": CATEGORICAL_PLOT_MAX_DISTINCT,
        "categorical_value_policy": _categorical_value_policy(info, cat_cols_filtered),
        "module_scores": module_scores,
        "module_scores_by_catalog": module_scores_by_catalog,
        "n_module_scores": n_modules,
        # per-cell score columns of each gene set ("Study/Experiment/module" -> {scanpy, ucell, ...}), for the plot
        # links of the Facet > GS list
        "module_score_columns": {m['key']: m['methods'] for m in module_scores},
        "score_method_counts": method_counts,
        "top_genes_fallback": top_genes_fallback,
        "has_duckdb": True,
        "update_pending": False,
        "de_studies": de_studies,
        # the Other DE matrices sit in the Facet tab group: not built without it
        "other_de": _other_de_view(api_url, db_id, de_studies, obs) if facets_on else None,
        # bulk datasets: samples, not cells (Genes / Genesets tabs, Stats card)
        "is_bulk": _view_category(db) == 'bulk',
        "de_total_contrasts": de_total_contrasts,
        "papers": _dataset_papers(api_url, db_id),
        "artefacts": _artefact_rows(request, db_id=db_id),
        # the Journal tab: GET /journal/status when the journal is on and takes notes (a site with a login)
        "journal": _journal_status(request),
        "facet_tests": facet_tests,
        "replicate": _replicate_view(info, (facet_tests or {}).get('replicate_source')) if facets_on else None,
        "caveats": caveats,
        "caveats_summary": caveats_summary,
        "publication_status": pub_status,
        "pub_icon": pub_icon,
        "status": dataset_status(db),
        "is_admin": _is_admin(request),
        "mv_ctx": {
            "scope": "dataset",
            "dataset": db_id,
            "id": "mv-modules-tab",
            # Lives in the hidden box #fxs-percell of the Facet > GS sub-tab; fetch /module-variability only when
            # that box opens. lazy_tab names the spinner.
            "lazy_tab": "facet-gs",
            "lazy_box": "fxs-percell",
            # The GS panel header carries the (i) for the explorer's help box.
            "about_in_header": True,
            # For the empty-state branching in _module_view.html: does this
            # dataset carry any facet (`ant_*`) obs columns at all?
            # No facets means variability cannot be computed, so the message
            # needs to say that plainly rather than "computing…".
            "has_canonical_tags": any(
                str(col).startswith("ant_")
                for col in (obs.get("categorical", []) or [])
                          + (obs.get("numerical", []) or [])
            ),
            # Authoritative kind lookup for THIS dataset's obs columns.
            # _module_view.html's plotUrl uses these to pick scatter vs box
            # per-tag_column, so a tag that's "canonically numerical" but
            # stored categorically on this dataset (e.g. ant_age as
            # "young"/"old") gets a box plot link, not a broken scatter.
            "obs_numerical":   list(obs.get("numerical", []) or []),
            "obs_categorical": list(obs.get("categorical", []) or []),
        },
    })


@router.get("/admin/edit/{folder_browse_id}/{dataset_browse_id}", response_class=HTMLResponse)
def edit_dataset_view(request: Request, folder_browse_id: str, dataset_browse_id: str):
    """Admin-only editor for a dataset's .md (curatable fields + markdown body).
    Most of the .md is machine-generated (id/sha256/n_obs/layer_stats/…) and is
    shown read-only or hidden; biology annotation lives in the .mus sidecar, not
    here. Loads/saves via ant-serve GET/PUT /databases/{db_id}/source."""
    group_id = _path_param(folder_browse_id)
    file_id = _path_param(dataset_browse_id)
    if not _is_admin(request):
        return _error_page(request, "Not authorized — admin only.", 403)
    return templates.TemplateResponse(request, "edit_dataset.html", {
        "group_id": group_id,
        "file_id": file_id,
        "db_id": f"{group_id}/{file_id}",
    })


# ── geneset routes ─────────────────────────────────────────────────────────────

@router.get("/about", response_class=HTMLResponse)
def about_view(request: Request):
    """Static 'about anthive' page — logo, what-it-is, live catalogue counts."""
    api_url = _api_url(request)
    n_datasets = n_collections = api_version = None
    n_unavailable = 0
    try:
        databases = _all_databases(api_url)
        n_datasets = len(databases)
        n_unavailable = sum(1 for db in databases if db.get('available') is False)
        n_collections = len({
            (db.get('group_id') or db['id'].split('/')[0]) for db in databases
        })
    except Exception as error:
        print(f"API error: {error}")
    try:
        api_version = _api_get(api_url, '/version').get('version')
    except Exception:
        pass
    return templates.TemplateResponse(request, "about.html", {
        "logo_data_uri": _LOGO_DATA_URI,
        "n_datasets": n_datasets,
        "n_collections": n_collections,
        "n_unavailable": n_unavailable if _is_admin(request) else 0,
        "api_version": api_version,
        "genesets_available": getattr(request.app.state, 'genesets_available', False),
    })


@router.get("/privacy", response_class=HTMLResponse)
def privacy_view(request: Request):
    """Privacy note: what the site stores, in the browser and on the server, and
    what reaches an AI provider when a user connects their own client over MCP."""
    return templates.TemplateResponse(request, "privacy.html", {})


@router.get("/help", response_class=HTMLResponse)
def help_view(request: Request):
    """User-facing cheat-sheet: what the site is, how to navigate, what the
    dataset tabs mean, facets, icons, and where preferences live.

    Reachable from the topbar 'Help' link. Purely informational — no
    server-side interactivity, no admin gate. Live catalogue counts are best-
    effort so the page renders even if the REST API is briefly unavailable.
    """
    api_url = _api_url(request)
    n_datasets: Optional[int] = None
    n_collections: Optional[int] = None
    n_genesets: Optional[int] = None
    try:
        databases = _all_databases(api_url)
        n_datasets = len(databases)
        n_collections = len({
            (db.get('group_id') or db['id'].split('/')[0]) for db in databases
        })
    except Exception as error:
        print(f"API error (help counts): {error}")
    try:
        genesets_payload = _api_get(api_url, '/genesets') or {}
        sets_list = genesets_payload.get('genesets') if isinstance(genesets_payload, dict) else None
        if isinstance(sets_list, list):
            n_genesets = len(sets_list)
    except Exception:
        pass
    return templates.TemplateResponse(request, "help.html", {
        "n_datasets": n_datasets,
        "n_collections": n_collections,
        "n_genesets": n_genesets,
        # auth.mode none (a public mirror): the help does not tell visitors to sign in
        "auth_mode": _api_guide_site_settings()['mode'],
        # local Authelia accounts: the password item for everyone, the Users page item for admins
        "local_accounts": _api_guide_site_settings()['mode'] == 'authelia' or _user_admin_on(),
        "user_admin_help": _user_admin_link(request),
        "user_admin_two_factor": _user_admin_settings().get('mode') == 'two_factor',
        "reset_by_mail": bool(_user_admin_settings().get('reset_by_mail')),
        # the same skills repository and install guide as the MCP page
        "skills_repo": ANTHIVE_SKILLS_REPO,
        "skills_install_guide": ANTHIVE_SKILLS_INSTALL_GUIDE,
        "skills_check_prompt": ANTHIVE_SKILLS_CHECK_PROMPT,
    })


def _api_guide_site_settings() -> Dict[str, Any]:
    """Login mode and configured public base URL for the API page.

    Read per render (cheap; tests and sites without a config fall back to
    the defaults). mode None means "not declared", which behaves like
    authelia/basic: the proxy asks for HTTP basic on /api.
    """
    try:
        from config import (get_auth_settings, get_library_upload_settings,  # noqa: PLC0415
                            load_config)
        cfg = load_config()
        auth = get_auth_settings(cfg)
        mode, admins = auth['mode'], set(auth['admins'])
        upload = get_library_upload_settings(cfg)
        upload_groups, max_pdf_mb = list(upload['upload_groups']), int(upload['max_pdf_mb'])
        public = str(((cfg.get('mcp') or {}).get('public_base_url')) or '').strip()
    except Exception:  # config unavailable (tests import this module bare)
        mode, admins, upload_groups, max_pdf_mb, public = None, set(), ['admins'], 25, ''
    return {'mode': mode, 'public_base_url': public.rstrip('/'), 'admins': admins,
            'upload_groups': upload_groups, 'max_pdf_mb': max_pdf_mb}


def _may_upload_papers(request: Request, settings: Dict[str, Any]) -> bool:
    """Whether the caller may add papers to the library.

    Mirrors ant-serve's ``_require_uploader`` (which stays authoritative):
    a signed-in user in one of ``library_upload_groups``, or, when admins
    may upload, an admin by group or (basic mode, no groups) by name in
    ``auth.admins``. Only decides whether the page SHOWS upload commands. The rule is
    ``auth_rules.headers_may_upload``.
    """
    return auth_rules.headers_may_upload(request.headers, settings['upload_groups'], settings)


def _site_base_url(request: Request, configured: str = '') -> str:
    """Public https base URL of this site, for copy-pasteable examples.

    The configured public URL wins. Otherwise the host the browser used
    (X-Forwarded-Host, then Host). The scheme is always https: the API
    sends a password with every request, so the examples never show http.
    """
    if configured:
        return configured
    host = (request.headers.get('x-forwarded-host') or request.headers.get('host')
            or 'localhost').split(',')[0].strip()
    return f"https://{host}"


@router.get("/api-guide", response_class=HTMLResponse, dependencies=[Depends(_require_ui('api'))])
def api_guide_view(request: Request):
    """How to use the REST API: login, first curl calls, pyvark, vark.

    The top-bar 'API' link and the user-menu 'API' entry land here; the page
    links on to the interactive docs (/api/docs). Examples are rendered with
    this site's own base URL and the signed-in user's name. The API version
    is best-effort (the page renders without it).
    """
    settings = _api_guide_site_settings()
    base_url = _site_base_url(request, settings['public_base_url'])
    api_version: Optional[str] = None
    api_released: Optional[str] = None
    try:
        version_payload = _api_get(_api_url(request), '/version') or {}
        api_version = version_payload.get('version') or None
        api_released = version_payload.get('released') or None
    except Exception as error:
        print(f"API error (api guide version): {error}")
    host = base_url.split('://', 1)[-1].split('/', 1)[0].split(':', 1)[0]
    return templates.TemplateResponse(request, "api_guide.html", {
        "base_url": base_url,
        "api_base": base_url + "/api",
        "netrc_host": host,
        "user": request.headers.get('remote-user') or '',
        "auth_mode": settings['mode'],
        "api_version": api_version,
        "api_released": api_released,
        "may_upload_papers": _may_upload_papers(request, settings),
        "upload_groups": settings['upload_groups'],
        "max_pdf_mb": settings['max_pdf_mb'],
    })


@router.get("/settings", response_class=HTMLResponse)
def settings_view(request: Request):
    """User-preferences page (per-browser, localStorage-only).

    Renders a shell with two controls:

    - **Module scoring algorithm** — scanpy (default) vs UCell. Read by the
      module drilldown (`_module_view.html`) and the module-variability
      heatmap (`geneset_variability.html`) via `window.antSettings`.
    - **Favourite genes** — comma/newline list; upper-cased on save. Read by
      the dataset Genes tab (star + top-pin) and the gene atlas
      (title marker) via `window.antSettings`.

    Nothing here is server-persisted; no server endpoint is called. Storage
    keys live under the shared `ant.remember.*` prefix used elsewhere.
    """
    return templates.TemplateResponse(request, "settings.html", {})


#: The public Anthive skills repository and its install guide (the one place
#: where the per-client install steps are kept up to date).
ANTHIVE_SKILLS_REPO = 'https://gitlab.kuleuven.be/bdslab/anthive/skills'
ANTHIVE_SKILLS_INSTALL_GUIDE = ANTHIVE_SKILLS_REPO + '/-/blob/main/INSTALL.md'
#: What a user asks their AI app before installing anything. The anthive-setup
#: skill answers it (finds every installed copy, reads the version, compares it
#: with the latest release and the server); an app without the skills does not
#: know it. Many users already have the skills from their Claude Team
#: organization, and a second personal copy gives every skill twice.
ANTHIVE_SKILLS_CHECK_PROMPT = 'Which version of the Anthive skills am I using?'

_MCP_NAME_SKIP_LABELS = {'www', 'anthive'}


def _mcp_connection_name(base_url: str) -> str:
    """A per-site MCP connection name such as ``anthive-intern``.

    Taken from the first meaningful host label of the site's public URL
    (``www`` and ``anthive`` are skipped when more labels follow), so users
    with several anthive servers get a distinct name per site. IP addresses
    and empty hosts fall back to plain ``anthive``.
    """
    host = base_url.split('://', 1)[-1].split('/', 1)[0].split(':', 1)[0].lower()
    if not host or re.fullmatch(r'[0-9.]+', host):
        return 'anthive'
    labels = [label for label in host.split('.') if label]
    while len(labels) > 1 and labels[0] in _MCP_NAME_SKIP_LABELS:
        labels = labels[1:]
    label = re.sub(r'[^a-z0-9-]+', '-', labels[0] if labels else '').strip('-')
    if not label or label == 'anthive':
        return 'anthive'
    return label if label.startswith('anthive-') else f'anthive-{label}'


def _mcp_skill_prompt(connection_name: str, site_url: str, api_url: str,
                      mcp_url: str, user: str) -> str:
    """The short prompt that asks the anthive-setup skill to connect an AI app.

    It holds only facts that are not secret: the connection name, the user
    name, the site, API and MCP server addresses (the MCP address without the
    personal token). The personal MCP link never goes into a chat; the skill
    tells the user where to put it themselves.
    """
    user_text = user or '<your Anthive user name>'
    return (
        f"Use the anthive-setup skill to connect this AI app to Anthive at {site_url}. "
        f"Use the connection name {connection_name}. "
        f"My Anthive user name is {user_text}. "
        f"The API address is {api_url} and the MCP server address is {mcp_url} "
        "(my personal MCP link is that address with a secret part added). "
        "Do not ask me to paste my MCP link into this chat. "
        "Tell me where to put it myself, in my own terminal or in this app's connector settings."
    )


@router.get("/account/mcp", response_class=HTMLResponse, dependencies=[Depends(_require_ui('mcp'))])
def account_mcp_view(request: Request):
    """Connect an AI app: check whether the skills are there and install them
    if not, let the anthive-setup skill connect MCP, and the signed-in user's
    private MCP links (create, show, copy, rotate, revoke) with per-client
    manual snippets.

    The page renders only facts that are not secret (connection name, user
    name, site, API and MCP server addresses without the token). Links and
    snippets are fetched client-side from ant-serve's /me/mcp (which
    identifies the user from the same proxy headers), so no token is ever in
    the HTML. This route refuses un-proxied access."""
    user = request.headers.get('remote-user')
    if not user:
        return templates.TemplateResponse(
            request, "account_mcp.html", {"signed_in": False}, status_code=401)
    site_url = _site_base_url(request, _api_guide_site_settings()['public_base_url']).rstrip('/')
    connection_name = _mcp_connection_name(site_url)
    api_url = site_url + '/api'
    mcp_url = site_url + '/mcp'
    return templates.TemplateResponse(
        request, "account_mcp.html",
        {"signed_in": True, "user": user, "is_admin": _is_admin(request),
         "mcp_connection_name": connection_name,
         "mcp_site_url": site_url,
         "mcp_api_url": api_url,
         "mcp_server_url": mcp_url,
         "mcp_skill_prompt": _mcp_skill_prompt(connection_name, site_url, api_url, mcp_url, user),
         "skills_repo": ANTHIVE_SKILLS_REPO,
         "skills_install_guide": ANTHIVE_SKILLS_INSTALL_GUIDE,
         "skills_check_prompt": ANTHIVE_SKILLS_CHECK_PROMPT})


@router.get("/admin/users", response_class=HTMLResponse, dependencies=[Depends(_require_user_admin)])
def admin_users_view(request: Request):
    """The admin page for local accounts. Everything comes client-side from the same-origin
    /api/admin/users routes; the page holds no account data and never a password."""
    settings = _user_admin_settings()
    return templates.TemplateResponse(request, "admin_users.html", {
        "actor": (request.headers.get('remote-user') or '').strip(),
        "two_factor": settings.get('mode') == 'two_factor',
        "reset_by_mail": bool(settings.get('reset_by_mail')),
        "site_url": _site_base_url(request, _api_guide_site_settings()['public_base_url']),
    })


@router.get("/admin/mcp-links", dependencies=[Depends(_require_ui('mcp'))])
def admin_mcp_links_view(request: Request):
    """The admin overview now lives on /account/mcp (section #all)."""
    return RedirectResponse("/account/mcp#all", status_code=307)


# Example genes on the /genes landing page: the one place to change them.
LANDING_EXAMPLE_GENES = ('PTPRG', 'APOE', 'TREM2', 'GFAP', 'MEIS1', 'CD9', 'P2RY12', 'AQP4')


@router.get("/genes", response_class=HTMLResponse)
def gene_index_view(request: Request, q: Optional[str] = None):
    """Gene atlas entry page: a search form that leads to /genes/{gene}.

    The top-bar "genes" link lands here. A submitted ``?q=`` (one gene or a
    comma-separated list) redirects to the atlas, so the form works without
    JavaScript.
    """
    query = ','.join(part.strip() for part in (q or '').split(',') if part.strip())
    if query:
        return RedirectResponse(url='/genes/' + url_quote(query, safe=','),
                                status_code=302)
    return templates.TemplateResponse(request, "genes.html", {
        "gene": "",
        "pill_map": {},
        "filter_opts": {'organism': [], 'cell_type': [], 'tissue': []},
        "dataset_annotations": {},
        "example_genes": LANDING_EXAMPLE_GENES,
        "logged_in": bool(request.headers.get('remote-user')),
    })


@router.get("/genes/{gene}", response_class=HTMLResponse)
def gene_view(request: Request, gene: str):
    """Single-gene cross-catalogue atlas — where is {gene} expressed?

    Server-renders the shell + a catalogue pill map (db_id → context pills,
    fast/cached); the (possibly slow, cold ~10-60s) per-gene cross-dataset stats
    are fetched client-side from /api/gene_stats_all so the page never blocks.

    Also passes dataset_annotations (same structure as the module view) so the
    client-side table can render hover popovers and populate facet filters
    (cell_type / tissue / system).
    """
    api_url = _api_url(request)
    pill_map: Dict[str, Dict] = {}
    # distinct values for the in-page filter dropdowns (server-side filter params
    # on /gene_stats_all: organism / cell_type / tissue), by frequency.
    _opt: Dict[str, Dict[str, int]] = {'organism': {}, 'cell_type': {}, 'tissue': {}}
    _field_for = {'organism': 'organism', 'cell_type': 'celltype', 'tissue': 'tissue'}
    try:
        for db in _all_databases(api_url):
            did = db.get('id') or ''
            if not did:
                continue
            pill_map[did] = {
                'group':    db.get('group_id') or did.split('/')[0],
                'organism': _summarize_meta_field([db], 'organism', abbrev_map=_ORGANISM_ABBREV),
                'celltype': _summarize_meta_field([db], 'celltype', abbrev_map=_CELLTYPE_ABBREV),
                'disease':  _summarize_meta_field([db], 'disease',  abbrev_map=_DISEASE_ABBREV),
            }
            for fkey, dbfield in _field_for.items():
                raw = db.get(dbfield)
                for item in (raw if isinstance(raw, list) else [raw]):
                    if item:
                        _opt[fkey][item] = _opt[fkey].get(item, 0) + 1
    except Exception as error:
        print(f"API error: {error}")
    filter_opts = {k: [v for v, _ in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))]
                   for k, c in _opt.items()}
    dataset_annotations = _build_dataset_annotations(api_url)
    return templates.TemplateResponse(request, "genes.html", {
        "gene": gene,
        "pill_map": pill_map,
        "filter_opts": filter_opts,
        "dataset_annotations": dataset_annotations,
        "view_dbs": _view_db_map(api_url) if ',' not in gene else {},
        "view_categories": VIEW_CATEGORIES,
    })


@router.get("/genes/{gene}/author-de")
def gene_author_de(request: Request, gene: str):
    """JSON: the author DE rows of one gene (the "Author DE (as published)" tab).

    Aggregated here because the API serves author DE per dataset only: the datasets with
    DE are found once (cached for an hour), then each is asked for the gene. Rows carry a
    plain contrast label; they are never combined with the facet results.
    """
    from fastapi.responses import JSONResponse
    try:
        rows, complete = _gene_author_de_answer(_api_url(request), gene)
    except AuthorDeBusy:
        retry_after = int(_AUTHOR_DE_RETRY_AFTER)
        return JSONResponse({'gene': gene, 'rows': [], 'status': 'busy', 'retry_after': retry_after},
                            status_code=503, headers={'Retry-After': str(retry_after)})
    except Exception as error:
        print(f"API error: {error}")
        return JSONResponse({'gene': gene, 'rows': [], 'error': 'unavailable'}, status_code=502)
    if not complete:
        return {'gene': gene, 'rows': rows, 'partial': True}
    return {'gene': gene, 'rows': rows}


def _geneset_search_rows(api_url: str) -> List[Dict[str, Any]]:
    """Compact rows of every gene set for the search box of ``/genesets`` (empty when the API fails).

    Each row has the ids needed to link the set, the names the search matches on (display name,
    module name, catalog = ``study/experiment``) and a few facts shown with a hit.
    """
    try:
        flat = _api_get(api_url, '/genesets') or {}
    except Exception as error:
        print(f"API error (/genesets search list): {error}")
        return []
    rows: List[Dict[str, Any]] = []
    for geneset in flat.get('genesets', []):
        study, experiment, name = geneset.get('study'), geneset.get('experiment'), geneset.get('name')
        if not (study and experiment and name):
            continue
        rows.append({
            'study': study, 'experiment': experiment, 'name': name,
            'display_name': geneset.get('display_name') or name,
            'n_genes': geneset.get('n_genes'),
            'celltypes': geneset.get('celltypes') or [],
            'organism': geneset.get('organism') or '',
            'n_scored': len([db for db in (geneset.get('scored_in') or []) if db]),
        })
    return rows


@router.get("/genesets", response_class=HTMLResponse)
def genesets_index(request: Request):
    """Genesets landing page.

    Renders a drilldown table of studies (one row per study). Filters for
    cell type and organism sit above the table (folder-style header
    popovers). starCAT was surfaced here previously, but the entry point
    is now hidden. Deep-links to ``/genesets/starcat/…`` still resolve
    via the dedicated route.
    """
    api_url = _api_url(request)
    # /genesets/studies returns one row per study with title/doi/journal/year/
    # authors/organisms/celltypes/methods pre-aggregated by the API.  Fall back
    # to an empty list if the endpoint is missing (older ant-serve).
    studies: List[Dict[str, Any]] = []
    total_genesets = 0
    try:
        payload = _api_get(api_url, '/genesets/studies') or {}
        studies = payload.get('studies') or []
        total_genesets = sum(int(row.get('n_genesets') or 0) for row in studies)
    except Exception as error:
        print(f"API error (/genesets/studies): {error}")
    # If /genesets/studies is unavailable (older API), fall back to the flat
    # list so the page still renders (without title/doi/year enrichment).
    if not studies:
        try:
            flat = _api_get(api_url, '/genesets') or {}
            genesets = flat.get('genesets', [])
        except Exception as error:
            print(f"API error (/genesets fallback): {error}")
            genesets = []
        per_study: Dict[str, Dict[str, Any]] = {}
        for geneset in genesets:
            study_name = geneset.get('study') or ''
            if not study_name:
                continue
            entry = per_study.setdefault(study_name, {
                'study': study_name,
                'organisms': set(),
                'celltypes': set(),
                'methods': set(),
                'n_experiments': set(),
                'n_genesets': 0,
                'title': '', 'doi': '', 'pmid': '', 'journal': '',
                'year': None, 'authors': [],
            })
            entry['n_genesets'] += 1
            entry['n_experiments'].add(geneset.get('experiment') or '')
            if geneset.get('organism'):
                entry['organisms'].add(geneset['organism'])
            for cell in geneset.get('celltypes') or []:
                if cell:
                    entry['celltypes'].add(cell)
            if geneset.get('method'):
                entry['methods'].add(geneset['method'])
        studies = []
        for study_name, entry in sorted(per_study.items()):
            studies.append({
                'study': study_name,
                'title': entry['title'], 'doi': entry['doi'],
                'pmid': entry['pmid'], 'journal': entry['journal'],
                'year': entry['year'], 'authors': entry['authors'],
                'organisms': sorted(entry['organisms']),
                'celltypes': sorted(entry['celltypes']),
                'methods': sorted(entry['methods']),
                'n_experiments': len(entry['n_experiments']),
                'n_genesets': entry['n_genesets'],
            })
        total_genesets = sum(int(row.get('n_genesets') or 0) for row in studies)

    active_group = request.query_params.get("group")

    # Group selector. starCAT was here previously; we keep the ``starcat``
    # route (``/genesets/starcat/{catalog_id}/modules/{module_name}``) and its
    # template alive for deep-links, but the tab is intentionally hidden on
    # this landing page. Find-by-gene remains available.
    groups = []
    if studies:
        groups.append({"key": "genesets", "label": "Gene sets", "count": len(studies)})
        # Reverse lookup: which sets/programs contain a given gene.
        groups.append({"key": "bygene", "label": "🔍 find by gene", "count": None})
    valid_keys = {g["key"] for g in groups}
    if active_group not in valid_keys:
        active_group = groups[0]["key"] if groups else "genesets"

    # dataset_annotations feeds the parent-dataset `(2)` badge on rendered
    # study rows and inside the drilldown.
    dataset_annotations = _build_dataset_annotations(api_url)
    return templates.TemplateResponse(request, "genesets.html", {
        "search_genesets": _geneset_search_rows(api_url),
        "studies": studies,
        "total": len(studies),
        "total_genesets": total_genesets,
        "groups": groups,
        "active_group": active_group,
        "dataset_annotations": dataset_annotations,
    })


@router.get("/genesets/variability", response_class=HTMLResponse)
def geneset_variability_view(request: Request):
    """Fleet-wide module-variability heatmap (REST 2.28 GET /module-variability):
    module × dataset, coloured by how much a chosen tag (braak / sex / cluster /
    …) explains of each module score's variance. Data is fetched client-side
    from /api/module-variability so this route only renders the shell.

    Registered BEFORE the /{study}/{experiment} route so 'variability' isn't
    swallowed as a study id."""
    from canonical_columns import CANONICAL_TAGS, NUMERICAL_TAGS
    # Fleet-wide dataset annotations — the column-header renderer uses this to
    # flag secondary datasets with a `(2)` badge. Same shape as the module view
    # consumes.
    dataset_annotations = _build_dataset_annotations(_api_url(request))
    return templates.TemplateResponse(request, "geneset_variability.html", {
        "canonical_tags": list(CANONICAL_TAGS),
        "numerical_tags": sorted(NUMERICAL_TAGS),
        "dataset_annotations": dataset_annotations,
    })


@router.get("/genesets/starcat/{catalog_id}/modules/{module_name}", response_class=HTMLResponse)
def geneset_starcat_module_view(request: Request, catalog_id: str, module_name: str):
    """One starCAT program (module): its top-N genes with weights, group, and
    biological description. Fetches /api/catalogs/starcat/{catalog_id}/modules/
    {module_name} client-side (REST 2.30). Registered BEFORE the generic
    /{study}/{experiment}/{name} route so 'starcat' isn't read as a study id."""
    return templates.TemplateResponse(request, "geneset_starcat.html", {
        "catalog_id": catalog_id,
        "module_name": module_name,
    })


@router.get("/facets", response_class=HTMLResponse, dependencies=[Depends(_require_ui('facets'))])
def facets_index(request: Request):
    """Top-level browser for the fleet's ``ant_*`` obs columns.

    One row per distinct facet name across all datasets. The heavy lifting
    happens server-side in ant-serve's ``/facets`` endpoint; this route
    just renders the table shell around the JSON payload.
    """
    api_url = _api_url(request)
    error: Optional[str] = None
    facets: List[Dict[str, Any]] = []
    definitions_status: Dict[str, Any] = {}
    skipped_unavailable: List[str] = []
    try:
        payload = _api_get(api_url, "/facets")
        skipped_unavailable = skipped_ids(payload)
        facets = payload.get("facets") or []
        definitions_status = payload.get("definitions_status") or {}
    except Exception as exc:
        error = f"Failed to load facets from ant-serve: {exc}"
    # facets_visible: the others are not shown for now (still in the data and
    # the API, flagged hidden_by_config). Admins get them as a list of links.
    for facet_row in facets:
        facet_row['scope_options'] = _facet_scope_options(facet_row.get('scopes'), None)
    hidden_facets = [f for f in facets if f.get("hidden_by_config")]
    facets = [f for f in facets if not f.get("hidden_by_config")]
    return templates.TemplateResponse(request, "facets.html", {
        "facets": facets,
        "n_facets": len(facets),
        "hidden_facets": hidden_facets,
        "is_admin": _is_admin(request),
        "definitions_status": definitions_status,
        "skipped_unavailable": skipped_unavailable,
        "error": error,
    })


@router.get("/donor-groups", response_class=HTMLResponse)
def donor_groups_view(request: Request):
    """Donor groups: datasets whose donors come from one donor collection,
    each marked primary data, reanalysis or unresolved (GET /donor-groups)."""
    api_url = _api_url(request)
    error: Optional[str] = None
    payload: Dict[str, Any] = {}
    try:
        payload = _api_get(api_url, "/donor-groups") or {}
    except Exception as exc:
        error = f"Failed to load donor groups from ant-serve: {exc}"
    groups = sorted(payload.get("groups") or [], key=lambda g: str(g.get("donor_group") or ""))
    return templates.TemplateResponse(request, "donor_groups.html", {
        "groups": groups,
        "n_ungrouped": payload.get("n_ungrouped"),
        "group_skipped": {str(g.get("donor_group")): skipped_ids(g.get("donors")) for g in groups},
        "error": error,
    })


@router.get("/facets/{facet_name}", response_class=HTMLResponse, dependencies=[Depends(_require_ui('facets'))])
def facet_detail_view(request: Request, facet_name: str):
    """Per-facet drilldown page.

    Header stats, value distribution across all carriers, and the top
    variable genesets from ``module_variability.parquet`` filtered on
    ``tag_column == facet``. The bare name of a tested facet redirects to its column.
    """
    current_name = canonical_facet(facet_name)
    if not current_name.startswith('ant_') and current_name in _FACET_TEST_LABELS:
        current_name = 'ant_' + current_name       # the bare name of a tested facet (braak) means its column
    if current_name != facet_name:
        return RedirectResponse(f"/facets/{url_quote(current_name, safe='')}", status_code=307)
    api_url = _api_url(request)
    error: Optional[str] = None
    facet_data: Dict[str, Any] = {}
    is_admin = _is_admin(request)
    visible = _facets_visible()
    if visible and facet_name not in visible and not is_admin:
        return _facet_hidden_page(request, facet_name, visible)
    requested_scope = request.query_params.get('scope') or ''
    if requested_scope not in _FACET_SCOPE_ORDER:
        requested_scope = ''
    try:
        # A cold /facets/{name} scans every carrying dataset (value counts
        # plus the per-dataset mapping); give it longer than the default.
        facet_data = _api_get_as_user(
            request, api_url,
            f"/facets/{url_quote(facet_name, safe='')}" + (f'?scope={requested_scope}' if requested_scope else ''),
            timeout=90)
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        # In tests the fake raises a bare HTTPError with no response attached;
        # treat that as 404 too so route logic exercises cleanly.
        if status == 404 or status is None:
            return templates.TemplateResponse(request, "facets.html", {
                "facets": [],
                "n_facets": 0,
                "error": f"Facet '{facet_name}' is not present in the catalog.",
            }, status_code=404)
        error = f"Failed to load facet '{facet_name}': {exc}"
    except Exception as exc:
        error = f"Failed to load facet '{facet_name}': {exc}"
    if facet_data.get("hidden_by_config") and not is_admin:
        return _facet_hidden_page(request, facet_name, visible)
    # The effects table is slow on a cold cache: the page renders first and
    # the table is fetched from /facets/{name}/effects-table.
    scope = facet_data.get('scope') or requested_scope or None
    scope_options = _facet_scope_options(facet_data.get('scopes'), scope)
    facet_effects_pending = (facet_name.startswith('ant_') and facet_name[4:] in _FACET_TEST_LABELS
                             and (scope is None or scope in _FACET_SCOPES_TESTED))
    variants = [{'name': 'ant_' + name, 'label': label, 'note': _FACET_VARIANT_NOTES.get(name, '')}
                for name, label in _FACET_VARIANTS.get(facet_name[4:], [])] if facet_name.startswith('ant_') else []
    non_carriers = facet_data.get("non_carriers") or []
    return templates.TemplateResponse(request, "facet.html", {
        "facet_scope": scope,
        "facet_scope_options": scope_options,
        "facet_variants": variants,
        "facet_dataset_scoped": (facet_data.get('definition') or {}).get('scope') == 'dataset',
        "facet_effects_pending": facet_effects_pending,
        "hidden_by_config": bool(facet_data.get("hidden_by_config")
                                 or (visible and facet_name not in visible)),
        "facet_name": facet_name,
        # one display label per facet (S9): the definition label, else the test label
        "facet_label_display": (facet_data.get('definition') or {}).get('label')
                               or _FACET_TEST_LABELS.get(facet_name[4:] if facet_name.startswith('ant_') else facet_name),
        "facet": facet_data,
        "definition": facet_data.get("definition") or {},
        "definitions_status": facet_data.get("definitions_status") or {},
        "non_carriers": non_carriers,
        "skipped_unavailable": skipped_ids(facet_data),
        "n_non_carriers_hinted": sum(1 for d in non_carriers if d.get("candidate_columns")),
        "n_non_carriers_declared": sum(1 for d in non_carriers if d.get("declared")),
        "error": error,
    })


@router.get("/facets/{facet_name}/effects-table", response_class=HTMLResponse, dependencies=[Depends(_require_ui('facets'))])
def facet_effects_table(request: Request, facet_name: str):
    """HTML fragment: the per dataset and cell type effects table of one facet.

    Fetched by ``facet.html`` after the page has rendered, because the
    underlying ``/facets/{name}/tests`` call can take seconds on a cold cache.
    Same visibility rule as the facet page.
    """
    visible = _facets_visible()
    variant = request.query_params.get('variant') or facet_name
    scope = request.query_params.get('scope') or None
    if scope is not None and scope not in _FACET_SCOPE_ORDER:
        return HTMLResponse('<p class="fx-none">Unknown scope.</p>', status_code=400)
    variants = [f'ant_{name}' for name, _ in _FACET_VARIANTS.get(facet_name[4:], [])] or [facet_name]
    if (visible and facet_name not in visible and not _is_admin(request)) \
            or not (facet_name.startswith('ant_') and facet_name[4:] in _FACET_TEST_LABELS) \
            or variant not in variants:
        return HTMLResponse('<p class="fx-none">No effects are shown for this facet.</p>', status_code=404)
    effects = _facet_tests_across(_api_url(request), variant, scope)
    return templates.TemplateResponse(request, "_facet_effects_across.html", {
        "facet_effects": effects, "facet_scope": scope,
        "skipped_unavailable": (effects or {}).get('skipped_unavailable') or []})


def _facet_hidden_page(request: Request, facet_name: str, visible: List[str]) -> HTMLResponse:
    """Short page for a facet outside facets_visible (non-admins)."""
    return templates.TemplateResponse(request, "facet.html", {
        "facet_name": facet_name,
        "facet": {},
        "hidden_notice": True,
        "facet_label_display": _FACET_TEST_LABELS.get(facet_name[4:] if facet_name.startswith('ant_') else facet_name),
        "visible_facets": visible,
        "definition": {},
        "definitions_status": {},
        "non_carriers": [],
        "n_non_carriers_hinted": 0,
        "n_non_carriers_declared": 0,
        "facet_effects_pending": False,
        "error": None,
    })


def _flatten_annotation_field(value: object) -> str:
    """Flatten a possibly-list annotation value to a comma-joined string.

    The REST API returns celltype/tissue as a string for single-valued datasets
    and as a list for multi-valued ones.  The JS filter calls .toLowerCase() on
    these values, which throws TypeError on arrays.  This helper ensures the
    embedded DS_ANNOT always contains plain strings.

    Args:
        value: A string, list of strings, or None/falsy.

    Returns:
        Comma-joined string, e.g. ``"microglial cell,macrophage"`` or ``""``.
    """
    if not value:
        return ''
    if isinstance(value, list):
        return ','.join(str(v) for v in value if v)
    return str(value)



# ── gene, geneset and facet views (new tabs next to the atlas / geneset / facet pages) ──

def _default_embedding(db: Dict[str, Any]) -> Optional[str]:
    """Embedding of the quick scatter icon of a dataset (None when it has none, which hides the icon).

    Preference: ``h5ad_embedding`` from ``.h5ad.mus`` when it is a visual layout; then a UMAP (``X_umap``, else
    one with "rna" in its name, else the first); then t-SNE (``X_tsne`` first); then any other visual layout;
    last PCA (``X_pca``, else the first PCA key; the plot page shows the first two components). Other latent
    spaces (X_scVI, X_harmony, ...) are never offered (``_is_visual_embedding``).
    """
    names = list((db.get('embeddings') or {}).keys())
    visual = [name for name in names if _is_visual_embedding(name)]
    hint = db.get('h5ad_embedding')
    if hint and hint in visual:
        return hint

    def pick(pattern: str, preferred: str) -> Optional[str]:
        found = sorted(name for name in visual if re.search(pattern, name, re.IGNORECASE))
        if not found:
            return None
        if preferred in found:
            return preferred
        return next((name for name in found if 'rna' in name.lower()), found[0])

    umap = pick(r'umap', 'X_umap')
    if umap:
        return umap
    tsne = pick(r't-?sne', 'X_tsne')
    if tsne:
        return tsne
    if visual:
        return visual[0]
    pcas = sorted(name for name in names if re.fullmatch(r'(x_)?pca', name, re.IGNORECASE))
    return pcas[0] if pcas else None


def _embedding_kind(name: Any) -> str:
    """Reader's name of an embedding key for tooltips: UMAP, t-SNE, PCA, else the key itself."""
    text = str(name or '')
    for pattern, label in ((r'umap', 'UMAP'), (r't-?sne', 't-SNE'), (r'pca', 'PCA')):
        if re.search(pattern, text, re.IGNORECASE):
            return label
    return text


templates.env.globals['embedding_kind'] = _embedding_kind


def _view_card(db: Dict[str, Any]) -> Dict[str, str]:
    """Plain-text facts for the hover card of a dataset name in the views (all strings, '' when unknown).

    ``authors`` is "First ... Last" of the collection's author list, ``year`` its year; the rest comes from
    the dataset's own annotation. Redaction is the API's: nothing here is read from outside ``/databases``.
    """
    collection = db.get('collection') if isinstance(db.get('collection'), dict) else {}
    names = [str(name) for name in (collection.get('authors') or []) if name]
    authors = names[0] if len(names) == 1 else (f'{names[0]} ... {names[-1]}' if len(names) > 2 else ' and '.join(names))
    basename = str(db.get('basename') or '')
    fields = {
        'basename': basename if basename and basename != (db.get('title') or '') else '',
        'collection': str(db.get('group') or collection.get('group') or ''),
        'authors': authors,
        'year': str(collection.get('year') or db.get('year') or ''),
        'organism': _flatten_annotation_field(db.get('organism')),
        'tissue': _flatten_annotation_field(db.get('tissue')),
        'region': _flatten_annotation_field(db.get('region')),
        'disease': _flatten_annotation_field(db.get('disease')),
        'technology': _flatten_annotation_field(db.get('technology')),
        'access': str(db.get('access') or ''),
    }
    return {key: str(value or '') for key, value in fields.items()}


def _view_modality(db: Dict[str, Any]) -> str:
    """Nuclei or cells, for the modality tag of a dataset row in the view panels.

    The API's ``modality`` field wins when it is served. Otherwise it is derived from
    ``suspension_type``: ``nucleus`` is "nuclei", a xenograft or chimera of ``cell`` is
    "sorted live cells", any other ``cell`` is "cells". Unknown or ``na`` gives "".
    """
    served = str(db.get('modality') or '').strip().lower()
    if served:
        return served
    suspension = str(db.get('suspension_type') or '').strip().lower()
    if suspension == 'nucleus':
        return 'nuclei'
    if suspension == 'cell':
        system = str(db.get('experimental_system') or '').lower()
        return 'sorted live cells' if system in ('xenograft', 'chimera') else 'cells'
    return ''


def _view_celltype_column(db: Dict[str, Any]) -> str:
    """Name of the per-cell cell type column of a dataset, '' when none is recognisable.

    Prefers the standardised ``ant_cell_type``, else a categorical column called
    ``cell_type`` / ``celltype`` (any case). Used for the "plot by cell type" link of the
    gene view.
    """
    obs = db.get('obs')
    categorical = obs.get('categorical') if isinstance(obs, dict) else None
    names = [name for name in (categorical or []) if isinstance(name, str)]
    if 'ant_cell_type' in names:
        return 'ant_cell_type'
    for name in names:
        if re.fullmatch(r'cell[_ ]?type', name, re.IGNORECASE):
            return name
    return ''


# One place for the dataset categories shown as tags in the gene view: key -> label, tooltip,
# and whether the category has per-cell cell types that may be averaged into a cell type row.
VIEW_CATEGORIES: Dict[str, Dict[str, Any]] = {
    'post_mortem': {'label': 'post-mortem', 'typed': True,
                    'tip': 'Human post-mortem brain tissue.'},
    'xenograft': {'label': 'xenograft', 'typed': True,
                  'tip': 'Human cells transplanted into a mouse brain (human in mouse).'},
    'biopsy': {'label': 'biopsy', 'typed': True,
               'tip': 'Fresh or live surgical biopsy tissue.'},
    'spatial': {'label': 'spatial', 'typed': False,
                'tip': 'Spatial transcriptomics: spots or segmented cells in a tissue section, no per-cell cell type call comparable to dissociated cells.'},
    'in_vitro': {'label': 'in vitro', 'typed': False,
                 'tip': 'Cultured cells, iPSC derivatives or organoids, not tissue.'},
    'bulk': {'label': 'bulk', 'typed': False,
             'tip': 'Bulk RNA-seq or proteomics: no single cells.'},
    'unclassified': {'label': 'unclassified', 'typed': False,
                     'tip': 'The experimental system of this dataset is not recorded.'},
}
_SPATIAL_TECHNOLOGIES = ('visium', 'xenium', 'slide-tags', 'slide_tags', 'novast', 'cosmx',
                         'stereo', 'merfish', 'slide-seq', 'spatial')


def _view_category(db: Dict[str, Any]) -> str:
    """Key of ``VIEW_CATEGORIES`` for a dataset, from experimental_system, technology and facet_scope."""
    system = _flatten_annotation_field(db.get('experimental_system')).lower()
    technology = _flatten_annotation_field(db.get('technology')).lower()
    scope = str(db.get('facet_scope') or '').lower()
    if 'bulk' in system or 'bulk' in technology or 'mass-spec' in technology:
        return 'bulk'
    if any(name in technology for name in _SPATIAL_TECHNOLOGIES):
        return 'spatial'
    if system.startswith('in_vitro') or 'organoid' in system or scope == 'in_vitro':
        return 'in_vitro'
    if 'xenograft' in system or 'chimera' in system or scope == 'xenograft_human_in_mouse':
        return 'xenograft'
    if 'biopsy' in system:
        return 'biopsy'
    if 'post_mortem' in system or 'postmortem' in system or scope == 'human_postmortem':
        return 'post_mortem'
    return 'unclassified'


def _view_db_map(api_url: str) -> Dict[str, Dict[str, Any]]:
    """Compact per-dataset facts the view panels need, keyed by db_id.

    ``celltype_col`` the per-cell cell type column (may be empty), ``scope`` is the facet scope, ``group`` the cell type group of the dataset-level
    cell type (empty when the dataset is mixed or has several cell types), ``human``
    whether the organism is human, ``secondary`` the reanalysis flag and ``modality``
    nuclei versus cells (``_view_modality``), ``category`` the dataset category (``_view_category``), ``facet_exclude_reason`` why the dataset is outside the facet layer ('' when it is inside), ``default_embedding`` the embedding of the quick scatter icons ('' when none), ``n_cells`` and ``card`` (the hover card facts, ``_view_card``). Empty when the API is unreachable.
    """
    result: Dict[str, Dict[str, Any]] = {}
    try:
        databases = _all_databases(api_url)
    except Exception as error:
        print(f"API error: {error}")
        return result
    for db in databases:
        db_id = db.get('id') or ''
        if not db_id:
            continue
        celltype = db.get('celltype')
        single = celltype if isinstance(celltype, str) else (celltype[0] if isinstance(celltype, list) and len(celltype) == 1 else None)
        group = celltype_groups.group_of(single) if single else ''
        if group == celltype_groups.UNMAPPED:
            group = ''
        result[db_id] = {
            'title': db.get('title') or db.get('basename') or db_id,
            'celltype_col': _view_celltype_column(db),
            'scope': db.get('facet_scope') or '',
            'group': group,
            'human': 'human' in _flatten_annotation_field(db.get('organism')).lower(),
            'secondary': bool(db.get('is_secondary')),
            'modality': _view_modality(db),
            'category': _view_category(db),
            'facet_exclude_reason': str(db.get('facet_exclude_reason') or ''),
            'default_embedding': _default_embedding(db) or '',
            'n_cells': db.get('n_cells'),
            'card': _view_card(db),
            # access tier badge and PI of the dataset rows (antViews.dsName, window.antTier)
            'tier': dataset_tier(db),
            'pi': owner_label(db.get('owner')),
            # "from <site>" badge for a copied dataset ('' on this site's own datasets)
            'from_site': copied_from_site(db),
        }
    return result


_AUTHOR_DE_TTL = 3600.0
# visibility ('user' / 'anonymous') -> {'at': time, 'studies': {db_id: [study, ...]}}
_author_de_state: Dict[str, Dict[str, Any]] = {}
_author_de_locks: Dict[str, threading.Lock] = {'user': threading.Lock(), 'anonymous': threading.Lock()}
# GitLab #74: the author DE tab asks every dataset with DE separately (the API has no cross-dataset
# DE route), so the calls are bounded site-wide, and per-gene answers are cached for a while.
_AUTHOR_DE_MAX_PARALLEL = 6
_author_de_slots = threading.BoundedSemaphore(_AUTHOR_DE_MAX_PARALLEL)
_AUTHOR_DE_GENE_TTL = 600.0
_AUTHOR_DE_GENE_CACHE_MAX = 512
_author_de_gene_cache: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
_author_de_gene_lock = threading.Lock()
_AUTHOR_DE_GENE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$')
# Requests for an uncached gene, computing or waiting for one that computes, hold an ant-browse worker
# thread each. At most _AUTHOR_DE_MAX_PENDING of them at once; the next one gets 503 "busy" at once
# instead of a thread, so a burst of distinct gene names cannot stall the rest of the UI. Concurrent
# requests for the same gene share one fan-out (_author_de_flights), and one fan-out stops waiting
# after _AUTHOR_DE_DEADLINE seconds: the rows that arrived are answered as partial and not cached.
_AUTHOR_DE_MAX_PENDING = 4
_author_de_pending = threading.BoundedSemaphore(_AUTHOR_DE_MAX_PENDING)
_AUTHOR_DE_DEADLINE = 40.0
_AUTHOR_DE_RETRY_AFTER = 5.0
_author_de_flights: Dict[Tuple[str, str], '_AuthorDeFlight'] = {}


class AuthorDeBusy(Exception):
    """Too many author DE requests for uncached genes at once; ask again in a few seconds."""


class _AuthorDeFlight:
    """One fan-out for one (visibility, gene): the first request computes, the others wait for it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.rows: Optional[List[Dict[str, Any]]] = None
        self.complete = False


def _author_de_api_get(api_url: str, path: str, timeout: float) -> Any:
    """``_api_get`` for the author DE fan-out, holding one of the site-wide slots."""
    with _author_de_slots:
        return _api_get(api_url, path, timeout=timeout)


def _author_de_studies(api_url: str) -> Dict[str, List[Dict[str, Any]]]:
    """db_id -> DE studies, for every dataset that has author DE (cached for an hour).

    One ``/databases/{id}/de`` call per dataset on the first request, in a small thread
    pool; later requests reuse the answer, so a gene page never repeats the scan.
    """
    from concurrent.futures import ThreadPoolExecutor
    # The answer depends on what the visitor may see (internal datasets need a
    # signed-in user), so a cached answer is reused only for the same kind.
    visibility = 'user' if _forwarded_identity().get('Remote-User') else 'anonymous'
    with _author_de_locks[visibility]:
        cached = _author_de_state.get(visibility)
        if cached and time.time() - cached['at'] < _AUTHOR_DE_TTL:
            return cached['studies']
        try:
            db_ids = [db['id'] for db in _all_databases(api_url) if db.get('id')]
        except Exception as error:
            print(f"API error: {error}")
            return {}

        def studies_of(db_id: str) -> Tuple[str, List[Dict[str, Any]]]:
            try:
                path = '/databases/' + '/'.join(url_quote(part, safe='') for part in db_id.split('/')) + '/de'
                return db_id, _author_de_api_get(api_url, path, timeout=20).get('studies') or []
            except Exception:
                return db_id, []
        with ThreadPoolExecutor(max_workers=8) as pool:
            found = {db_id: studies for db_id, studies in pool.map(_with_request_identity(studies_of), db_ids)
                     if studies}
        _author_de_state[visibility] = {'at': time.time(), 'studies': found}
        return found


_DE_PSEUDOBULK_METHODS = ('pseudobulk', 'deseq2', 'edger', 'limma', 'dream')


# Plain labels for common DE model terms (the raw term stays in the tooltip).
_DE_TERM_LABELS = {'sex': 'sex', 'sex_donor': 'sex of the donor', 'sex_mouse': 'sex of the host mouse', 'strain': 'host strain',
                   'genotype': 'genotype', 'treatment': 'treatment', 'cluster': 'cluster', 'condition': 'condition'}
# Model terms a biologist cannot use directly (de_labels.DE_TECHNICAL_TERM) are shown behind a "technical terms" toggle.


def _de_term_label(term: Any) -> str:
    """Display label of a DE model term ('Sex_donor' -> 'sex of the donor'; unknown terms with spaces for underscores)."""
    raw = str(term or '').strip()
    return _DE_TERM_LABELS.get(raw.lower(), raw.replace('_', ' '))


def _de_row_label(term: str, contrast: str, reference: Any) -> str:
    """A plain row label for one (term, contrast) of a stored DE study ('3 vs all (cluster)', 'K vs W (genotype)')."""
    term_text = _de_term_label(term)
    contrast = str(contrast or '').strip()
    if ' - ' in contrast:
        left, right = contrast.split(' - ', 1)
        return f"{left.strip()} vs {right.strip()} ({term_text})"
    if reference == 'vsgrandmean':
        return f"{contrast} vs all ({term_text})"
    if '_vs_' in contrast:
        return f"{contrast.replace('_vs_', ' vs ')} ({term_text})"
    return f"{term_text}: {contrast}" if contrast else term_text


def _de_subset(subset_filter: Any, categorical: List[str]) -> Dict[str, str]:
    """The plot page ``subset=`` value and a label for a study's subset filter; empty query when not expressible."""
    if not subset_filter:
        return {'query': '', 'label': 'all cells', 'note': ''}
    if isinstance(subset_filter, dict) and len(subset_filter) == 1:
        column, value = next(iter(subset_filter.items()))
        values = value if isinstance(value, list) else [value]
        if column in categorical and all(isinstance(v, (str, int, float)) for v in values):
            text = ', '.join(str(v) for v in values)
            return {'query': f'{column}:{",".join(str(v) for v in values)}', 'label': text, 'note': ''}
    return {'query': '', 'label': 'study subset', 'note': 'the study subset cannot be expressed as a plot filter, so the plots use all cells'}


def _other_de_view(api_url: str, db_id: str, studies: List[Dict[str, Any]], obs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The stored DE studies of a dataset as matrices for the Facet > Gene ("gene" target) and GS ("module")
    sub-tabs: one row per (term, contrast) with the significant genes at padj < 0.05 split up / down
    (``/de/{study}/summary``, API 2.45), one column for the cells the study covers. None without studies."""
    if not studies:
        return None
    categorical = list(obs.get('categorical', []) or [])
    lower = {name.lower(): name for name in categorical}
    out: Dict[str, List[Dict[str, Any]]] = {'gene': [], 'module': []}
    for study in studies:
        study_id = study.get('study_id')
        try:
            summary = _api_get(api_url, f'/databases/{db_id}/de/{url_quote(str(study_id), safe="")}/summary')
        except Exception:
            continue
        if not isinstance(summary, dict) or 'contrasts' not in summary:
            continue
        subset = _de_subset(summary.get('subset_filter'), categorical)
        level = de_method_level(summary.get('method'))
        cell_level = level == 'cell'
        rows = []
        for item in summary['contrasts']:
            if str(item.get('term')) == 'intercept':
                continue
            count = int(item.get('n_sig') or 0)
            column = lower.get(str(item.get('term') or '').lower())
            if column is None and summary.get('cluster_obs_column') and 'cluster' in str(item.get('term') or '').lower():
                column = summary['cluster_obs_column']
            rows.append({'term': item.get('term'), 'contrast': item.get('contrast'),
                         'label': _de_row_label(item.get('term'), item.get('contrast'), summary.get('reference_type')),
                         'n': count, 'n_up': item.get('n_up'), 'n_down': item.get('n_down'), 'n_tested': item.get('n_genes'),
                         # cell-level models: one flat colour, never a count scale (their p values are not comparable)
                         'level': 'cell' if cell_level else _fxg_level(count), 'efftype': item.get('efftype'),
                         'obs_column': column})
        # group the rows by term; technical terms (batches, interactions, per line terms) go behind a toggle
        groups: List[Dict[str, Any]] = []
        for row in rows:
            if not groups or groups[-1]['term'] != row['term']:
                groups.append({'term': row['term'], 'label': _de_term_label(row['term']), 'rows': [],
                               'technical': bool(DE_TECHNICAL_TERM.search(str(row['term'] or '')))})
            groups[-1]['rows'].append(row)
        for group in groups:
            group['collapsed'] = len(group['rows']) > 5
        target = 'module' if str(summary.get('target') or '').lower() == 'module' else 'gene'
        covariates = summary.get('covariates')
        out[target].append({
            'study_id': study_id, 'name': summary.get('name') or study_id, 'method': summary.get('method') or '',
            'level': level, 'cell_level': cell_level, 'has_mean': level.startswith('donor'), 'n_cells': summary.get('n_cells_total'),
            'groups': [g for g in groups if not g['technical']], 'technical_groups': [g for g in groups if g['technical']],
            'description': summary.get('description'), 'reference_type': summary.get('reference_type'),
            'covariates': ', '.join(covariates) if isinstance(covariates, list) else covariates,
            'subset_filter': summary.get('subset_filter'), 'source': summary.get('source'), 'notes': summary.get('notes'),
            'subset': subset, 'rows': rows, 'key': re.sub(r'[^A-Za-z0-9_-]', '-', str(study_id)),
        })
    if not out['gene'] and not out['module']:
        return None
    return out


def _plain_de_label(row: Dict[str, Any], study: Dict[str, Any]) -> str:
    """A reader's label for one author DE row: what was compared, in plain words."""
    term = str(row.get('term') or '').replace('_', ' ').strip()
    contrast = str(row.get('contrast') or '').strip()
    reference = study.get('reference_type')
    if ' - ' in contrast:
        left, right = contrast.split(' - ', 1)
        return f"{left.strip()} versus {right.strip()} ({term})"
    if reference == 'vsgrandmean':
        return f"{contrast} versus the average of all levels ({term})"
    if reference == 'vsreference':
        return f"{contrast.replace('_vs_', ' versus ')} ({term})"
    return f"{term}: {contrast}" if contrast else term


def _gene_author_de_answer(api_url: str, gene: str) -> Tuple[List[Dict[str, Any]], bool]:
    """(rows, complete) of one gene: the author DE rows across every dataset that has DE.

    A name that is not a plausible gene symbol gets no rows and makes no API call. Complete answers are
    cached per visibility and gene for ``_AUTHOR_DE_GENE_TTL`` seconds (at most
    ``_AUTHOR_DE_GENE_CACHE_MAX`` genes), and the per-dataset calls share the site-wide slots. A miss
    takes one of ``_AUTHOR_DE_MAX_PENDING`` places or raises ``AuthorDeBusy``; concurrent misses for
    the same gene wait for the first one's fan-out instead of starting their own.
    """
    if not _AUTHOR_DE_GENE_RE.match(gene or ''):
        return [], True
    visibility = 'user' if _forwarded_identity().get('Remote-User') else 'anonymous'
    key = (visibility, gene.upper())
    with _author_de_gene_lock:
        hit = _author_de_gene_cache.get(key)
        if hit and time.time() - hit[0] < _AUTHOR_DE_GENE_TTL:
            return [dict(row) for row in hit[1]], True
    if not _author_de_pending.acquire(blocking=False):
        raise AuthorDeBusy()
    try:
        with _author_de_gene_lock:
            hit = _author_de_gene_cache.get(key)
            if hit and time.time() - hit[0] < _AUTHOR_DE_GENE_TTL:
                return [dict(row) for row in hit[1]], True
            flight = _author_de_flights.get(key)
            leader = flight is None
            if leader:
                flight = _author_de_flights[key] = _AuthorDeFlight()
        if not leader:
            flight.done.wait(_AUTHOR_DE_DEADLINE + 5)
            if flight.rows is None:          # the first request failed or is still running
                raise AuthorDeBusy()
            return [dict(row) for row in flight.rows], flight.complete
        try:
            rows, complete = _gene_author_de_rows_uncached(api_url, gene)
            flight.rows, flight.complete = rows, complete
            if complete:
                with _author_de_gene_lock:
                    if len(_author_de_gene_cache) >= _AUTHOR_DE_GENE_CACHE_MAX:
                        oldest = min(_author_de_gene_cache, key=lambda cache_key: _author_de_gene_cache[cache_key][0])
                        _author_de_gene_cache.pop(oldest, None)
                    _author_de_gene_cache[key] = (time.time(), rows)
        finally:
            with _author_de_gene_lock:
                _author_de_flights.pop(key, None)
            flight.done.set()
        return [dict(row) for row in rows], complete
    finally:
        _author_de_pending.release()


def _gene_author_de_rows_uncached(api_url: str, gene: str) -> Tuple[List[Dict[str, Any]], bool]:
    """(rows, complete): rows of the datasets that answered within ``_AUTHOR_DE_DEADLINE`` seconds."""
    from concurrent.futures import ThreadPoolExecutor, wait
    studies_by_db = _author_de_studies(api_url)
    titles = {}
    try:
        for db in _all_databases(api_url):
            titles[db.get('id')] = db
    except Exception:
        pass

    def rows_of(db_id: str) -> List[Dict[str, Any]]:
        try:
            path = '/databases/' + '/'.join(url_quote(part, safe='') for part in db_id.split('/')) + '/de/by-gene/' + url_quote(gene, safe='')
            payload = _author_de_api_get(api_url, path, timeout=30)
        except Exception:
            return []
        by_id = {study.get('study_id'): study for study in studies_by_db.get(db_id, [])}
        db = titles.get(db_id) or {}
        out = []
        for row in payload.get('rows') or []:
            if row.get('term') == 'intercept' or (row.get('padj') is None and row.get('pvalue') is None):
                continue
            study = by_id.get(row.get('study_id')) or {}
            out.append({
                'db_id': db_id, 'title': db.get('title') or db_id, 'collection': db.get('group') or db.get('group_id') or '',
                'study': row.get('study_name') or row.get('study_id'), 'method': row.get('method') or study.get('method') or '',
                'term': row.get('term') or '', 'contrast': row.get('contrast') or '', 'label': _plain_de_label(row, study),
                'log2fc': row.get('log2fc'), 'padj': row.get('padj'), 'pvalue': row.get('pvalue'),
                'effsize': row.get('effsize'), 'efftype': row.get('efftype'), 'study_id': row.get('study_id'),
                'target': study.get('target') or 'gene',
            })
        return out
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        worker = _with_request_identity(rows_of)
        futures = [pool.submit(worker, db_id) for db_id in studies_by_db]
        finished, unfinished = wait(futures, timeout=_AUTHOR_DE_DEADLINE)
    finally:
        # Never wait for stragglers: queued calls are dropped, running ones end with their own timeout.
        pool.shutdown(wait=False, cancel_futures=True)
    collected = [row for future in futures if future in finished for row in future.result()]
    collected.sort(key=lambda row: (row['padj'] if row['padj'] is not None else 2.0))
    return collected[:200], not unfinished


# ── drilldown facet derivation ─────────────────────────────────────────────
# The old "system" facet conflated assay type (bulk, spatial, sc) with
# biosample preparation (xenograft, post-mortem, fresh brain). Split into two
# clean axes for the module-view and gene-atlas drilldowns.

_SPATIAL_TECH_TOKENS = frozenset({
    'visium', 'xenium', 'merfish', 'cosmx', 'stereo', 'novast',
    'slide-seq', 'slide-tags', 'slide_tags', 'slide_seq',
})

_BULK_TECH_TOKENS = frozenset({
    'bulk', 'bulk_rna', 'bulk-rna',
})


def _derive_technology(db: Dict[str, Any]) -> str:
    """Derive a coarse technology category for drilldown faceting.

    Priority order:
    1. ``suspension_type`` = nucleus → "single nucleus"
    2. ``suspension_type`` = cell   → "single cell" (unless overridden below)
    3. Technology string contains a spatial token → "spatial"
    4. Technology string contains a bulk token → "bulk"
    5. Fallback → "single cell" (safe default for 10x etc.)

    ``chimera`` and ``xenograft`` entries carry ``suspension_type=cell`` and
    10x technology, so they correctly land in "single cell".

    Args:
        db: A single database-info dict from the REST API.

    Returns:
        One of: ``"single cell"``, ``"single nucleus"``, ``"spatial"``,
        ``"bulk"``, or ``""`` (empty string when technology is absent/unknown).
    """
    tech_raw = _flatten_annotation_field(db.get('technology')).lower()
    susp = str(db.get('suspension_type') or '').strip().lower()

    # Bulk and spatial override suspension_type because suspension_type='na'
    # for both; check them first.
    for token in _SPATIAL_TECH_TOKENS:
        if token in tech_raw:
            return 'spatial'
    for token in _BULK_TECH_TOKENS:
        if token in tech_raw:
            return 'bulk'
    if 'mass-spectrometry' in tech_raw or 'mass_spectrometry' in tech_raw:
        return 'bulk'

    # Single-cell vs single-nucleus is determined by suspension_type.
    if susp == 'nucleus':
        return 'single nucleus'
    if susp == 'cell':
        return 'single cell'
    if susp == 'na':
        # Fallback: bulk or spatial already handled above; na alone with no
        # recognisable spatial/bulk token — treat as bulk (conservative).
        return 'bulk'
    # No useful data.
    if not tech_raw:
        return ''
    return 'single cell'


# Biosample display-name map.  Raw mus vocab values → human-readable labels.
# ``chimera`` is a xenograft variant (developmental iPSC-in-mouse host);
# collapse to "xenograft" in the display layer; raw mus value is unchanged.
_BIOSAMPLE_MAP: Dict[str, str] = {
    'xenograft':         'xenograft',
    'chimera':           'xenograft',  # chimera = developmental xenograft
    'post_mortem_tissue': 'post-mortem',
    'post-mortem':       'post-mortem',
    'post_mortem':       'post-mortem',
    'live_biopsy':       'fresh',
    'fresh':             'fresh',
    'in_vitro_2d':       'in-vitro',
    'in_vitro':          'in-vitro',
    'organoid':          'in-vitro',
    'bulk_tissue':       '',  # biosample undefined for pure bulk — omit
}


def _derive_biosample(db: Dict[str, Any]) -> str:
    """Derive a display-level biosample category from experimental_system.

    Maps the mus ``experimental_system`` vocabulary to a clean set of
    display labels.  ``chimera`` is collapsed to ``xenograft`` because both
    represent iPSC/ESC-derived cells hosted in a non-native brain.
    ``bulk_tissue`` is left empty — the biosample axis is not meaningful for
    bulk RNA-seq that has no single-cell resolution.

    Args:
        db: A single database-info dict from the REST API.

    Returns:
        One of: ``"xenograft"``, ``"post-mortem"``, ``"fresh"``,
        ``"in-vitro"``, or ``""`` (empty for bulk or unmapped values).
    """
    raw = str(db.get('experimental_system') or '').strip().lower().replace('-', '_').replace(' ', '_')
    return _BIOSAMPLE_MAP.get(raw, raw.replace('_', '-') if raw else '')


def _md_first_paragraph(markdown_body: str, max_chars: int) -> str:
    """Extract the first non-heading paragraph from a markdown body.

    Skips leading ``# Title`` lines and returns the first non-blank paragraph
    as plain text (strip markdown emphasis), truncated to ``max_chars``.

    Args:
        markdown_body: Raw markdown string (may be empty or None-cast).
        max_chars: Maximum character count before an ellipsis is appended.

    Returns:
        Plain-text first paragraph or empty string.
    """
    if not markdown_body:
        return ''
    lines = markdown_body.split('\n')
    # Skip leading heading lines and blanks.
    para_lines: list = []
    in_para = False
    for line in lines:
        stripped = line.strip()
        if not in_para:
            if not stripped or stripped.startswith('#'):
                continue
            in_para = True
        else:
            if not stripped:
                break  # end of first paragraph
        # Strip markdown emphasis (*bold*, _italic_) — naive but good enough.
        cleaned = re.sub(r'[*_`]', '', stripped)
        para_lines.append(cleaned)
    text = ' '.join(para_lines).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + '…'
    return text


def _build_dataset_annotations(api_url: str) -> Dict[str, Dict[str, str]]:
    """Return a per-db_id annotation map for client-side facet filtering and popovers.

    Keys returned per entry:

    - ``celltype``, ``tissue``: comma-joined strings for facet filters.
    - ``technology``: derived coarse tech category — "single cell", "single
      nucleus", "spatial", or "bulk".  Derived from ``suspension_type`` +
      ``technology`` via :func:`_derive_technology`.
    - ``biosample``: derived biosample category — "xenograft", "post-mortem",
      "fresh", or "in-vitro".  Derived from ``experimental_system`` via
      :func:`_derive_biosample`.  Empty for bulk datasets.
    - ``system``: **deprecated**; kept for one release as the biosample value
      (callers that read ``system`` still work, but prefer ``biosample``).
    - ``title``: dataset display title.
    - ``n_cells``: cell count as a string (empty when unknown).
    - ``contributor``: contributor name string.
    - ``collection_name``: display name of the parent collection.
    - ``collection_desc``: first paragraph of the collection's markdown body
      (plain text, up to 200 chars).
    - ``dataset_desc``: first paragraph of the dataset's description field
      (plain text, up to 300 chars).

    All values are plain strings so JS ``.toLowerCase()`` is safe. Multi-valued
    fields are comma-joined (e.g. ``"microglial cell,macrophage"``).

    Args:
        api_url: Base URL for the ant-serve REST API.

    Returns:
        Dict mapping db_id to annotation + display-info strings.
    """
    try:
        databases = _all_databases(api_url)
    except Exception:
        return {}
    result: Dict[str, Dict[str, str]] = {}
    for db in databases:
        db_id = db.get('id') or ''
        if not db_id:
            continue
        n_obs = db.get('n_obs') or db.get('n_cells') or ''
        collection_meta = db.get('collection') or {}
        collection_name = str(collection_meta.get('group') or '').strip()
        coll_desc_raw = str(collection_meta.get('description') or '').strip()
        collection_desc = _md_first_paragraph(coll_desc_raw, 200)
        ds_desc_raw = str(db.get('description') or db.get('summary') or '').strip()
        dataset_desc = _md_first_paragraph(ds_desc_raw, 300)
        technology = _derive_technology(db)
        biosample = _derive_biosample(db)
        result[db_id] = {
            'celltype': _flatten_annotation_field(db.get('celltype')),
            'tissue': _flatten_annotation_field(db.get('tissue')),
            'technology': technology,
            'biosample': biosample,
            'system': biosample,  # deprecated alias — remove in a future release
            'title': str(db.get('title') or ''),
            'n_cells': str(n_obs) if n_obs else '',
            'contributor': str(db.get('contributor') or ''),
            'collection_name': collection_name,
            'collection_desc': collection_desc,
            'dataset_desc': dataset_desc,
            # secondary marker — the client renders a `(2)` badge next to the
            # dataset id when true. Boolean so JS can `if (ann.is_secondary)`
            # without truthiness surprises on empty strings.
            'is_secondary': bool(db.get('is_secondary')),
        }
    return result


def _preselect_cell_types(metadata: Dict[str, Any]) -> List[str]:
    """Return the cell-type preselection list from experiment metadata.

    Reads ``celltypes`` from the experiment's index.md frontmatter (ant-serve
    passes it through as ``metadata.celltypes``). Returns the list as-is when
    non-empty; empty list means no preselection. The JS treats a single-entry
    list the same as a scalar preselect, and OR-selects multiple entries.
    """
    celltypes = metadata.get('celltypes') or []
    return [ct for ct in celltypes if ct] if isinstance(celltypes, list) else []


@router.get("/genesets/{study}/{experiment}", response_class=HTMLResponse)
def geneset_experiment_view(request: Request, study: str, experiment: str):
    api_url = _api_url(request)
    try:
        payload = _api_get(api_url, f'/genesets/{url_quote(study, safe="")}/{url_quote(experiment, safe="")}')
    except Exception as error:
        print(f"API error: {error}")
        return templates.TemplateResponse(
            request, "genesets.html",
            {"by_study": {}, "error": f"Experiment {study}/{experiment} not found"},
            status_code=404,
        )

    body_html = _store_markdown(payload.get('body') or '')
    meta = payload.get('metadata', {})
    catalog = f"{study}/{experiment}"
    dataset_annotations = _build_dataset_annotations(api_url)

    return templates.TemplateResponse(request, "geneset_experiment.html", {
        "study": study,
        "experiment": experiment,
        "metadata": meta,
        "body_html": body_html,
        "genesets": payload.get('genesets', []),
        "dataset_annotations": dataset_annotations,
        "mv_ctx": {
            "scope": "module",
            "module_catalog": catalog,
            "module_name": None,
            "id": "mv-experiment",
            "dataset_annotations": dataset_annotations,
            "tissue_ancestors": _TISSUE_ANCESTORS,
            "preselect_cell_types": _preselect_cell_types(meta),
        },
    })


def _geneset_provenance(api_url: str, payload: Dict[str, Any], study: str, experiment: str) -> Dict[str, Any]:
    """Where a gene set comes from, for the header of its page.

    Args:
        api_url: Base URL of the REST API.
        payload: The ``/genesets/{study}/{experiment}/{name}`` answer.
        study: Study folder of the gene set.
        experiment: Experiment (catalog) folder of the gene set.

    Returns:
        ``{items, papers, description}``: ``items`` are ``(label, text, href)`` rows (href may be empty) for
        experiment, method, organism, source dataset and who derived it; ``papers`` the source-paper cards of the
        source dataset (empty when the library is off); ``description`` the experiment description.
    """
    experiment_meta = payload.get('experiment_metadata') or {}
    geneset_meta = payload.get('geneset_metadata') or {}
    parent = payload.get('parent_dataset') or experiment_meta.get('parent_dataset') or ''
    items: List[Tuple[str, str, str]] = []
    experiment_name = experiment_meta.get('name') or f'{study}/{experiment}'
    items.append(('Experiment', experiment_name, f'/genesets/{study}/{experiment}'))
    method = payload.get('method') or experiment_meta.get('method')
    software = experiment_meta.get('software')
    if method:
        items.append(('Method', f'{method}' + (f' ({software})' if software and software != method else ''), ''))
    if payload.get('organism'):
        items.append(('Organism', str(payload['organism']), ''))
    if parent:
        parts = str(parent).split('/')
        items.append(('Source dataset', str(parent), f'/browse/{parts[0]}/{parts[1]}' if len(parts) == 2 else ''))
    derived = experiment_meta.get('derived_by') or geneset_meta.get('derived_by')
    if derived:
        items.append(('Derived by', str(derived), ''))
    papers = [card for card in _dataset_papers(api_url, str(parent)) if card.get('role') == 'source'][:2] if parent else []
    return {'items': items, 'papers': papers, 'description': (experiment_meta.get('description') or '').strip()}


@router.get("/genesets/{study}/{experiment}/{name}", response_class=HTMLResponse)
def geneset_view(request: Request, study: str, experiment: str, name: str):
    api_url = _api_url(request)
    try:
        payload = _api_get(api_url, f'/genesets/{url_quote(study, safe="")}/{url_quote(experiment, safe="")}/'
                                    f'{url_quote(name, safe="")}')
    except Exception as error:
        print(f"API error: {error}")
        return templates.TemplateResponse(
            request, "genesets.html",
            {"by_study": {}, "error": f"Geneset {study}/{experiment}/{name} not found"},
            status_code=404,
        )

    geneset_body_html = _store_markdown(payload.get('geneset_body') or '')
    experiment_body_html = _store_markdown(payload.get('experiment_body') or '')

    catalog = f"{study}/{experiment}"
    dataset_annotations = _build_dataset_annotations(api_url)
    # Prefer experiment-level celltypes (from experiment_metadata); fall back to
    # the top-level geneset metadata if the server merges them differently.
    exp_meta = payload.get('experiment_metadata') or payload.get('metadata') or {}
    preselect_cts = _preselect_cell_types(exp_meta)

    return templates.TemplateResponse(request, "geneset.html", {
        "study": study,
        "experiment": experiment,
        "name": name,
        "payload": payload,
        "geneset_body_html": geneset_body_html,
        "experiment_body_html": experiment_body_html,
        # Exposed to the outer geneset.html scope so parent_dataset / scored_in
        # chips can render a `(2)` badge for secondary datasets.
        "dataset_annotations": dataset_annotations,
        "view_dbs": _view_db_map(api_url),
        "view_categories": VIEW_CATEGORIES,
        "view_payload": {k: payload.get(k) for k in ('scored_in', 'column_name', 'direction', 'n_genes', 'quality_sensitive', 'genes', 'ranks', 'format', 'display_name')},
        "provenance": _geneset_provenance(api_url, payload, study, experiment),
        "mv_ctx": {
            "scope": "module",
            "module_catalog": catalog,
            "module_name": name,
            "id": "mv-varies-most",
            "dataset_annotations": dataset_annotations,
            "tissue_ancestors": _TISSUE_ANCESTORS,
            "preselect_cell_types": preselect_cts,
        },
    })


@router.get("/genesets/{study}", response_class=HTMLResponse)
def geneset_study_view(request: Request, study: str):
    """Per-study drilldown of experiments and their genesets.

    Reached from a row click on the ``/genesets`` landing table. Renders a
    table of experiments; each row expands into the genesets that live
    under it. Registered AFTER every other ``/genesets/…`` route because
    the single-segment pattern would otherwise swallow ``variability``
    and ``starcat`` deep-links.
    """
    api_url = _api_url(request)
    try:
        payload = _api_get(api_url, '/genesets') or {}
        all_genesets = payload.get('genesets') or []
    except Exception as error:
        print(f"API error: {error}")
        all_genesets = []

    study_genesets = [g for g in all_genesets if g.get('study') == study]
    if not study_genesets:
        return templates.TemplateResponse(
            request, "genesets.html",
            {
                "studies": [],
                "groups": [],
                "active_group": "genesets",
                "error": f"Study {study} not found",
            },
            status_code=404,
        )

    # Group into experiments, fetch experiment-level metadata once each so
    # organism / celltypes / method / description are available.
    experiments: List[Dict[str, Any]] = []
    seen_experiments: Dict[str, List[Dict[str, Any]]] = {}
    for geneset in study_genesets:
        exp_name = geneset.get('experiment') or ''
        seen_experiments.setdefault(exp_name, []).append(geneset)

    study_provenance = {
        'doi': '',
        'pmid': '',
        'journal': '',
        'title': '',
        'year': None,
        'authors': [],
        'body': '',
    }
    # Seed provenance from the study-level index.md via /genesets/studies.
    # Falls through to experiment.annotation.doi below when the study has no
    # index.md of its own (e.g. LuChen2025, Mancuso2024, Sierksma2025).
    try:
        studies_payload = _api_get(api_url, '/genesets/studies') or {}
        for row in studies_payload.get('studies') or []:
            if row.get('study') == study:
                study_provenance['title'] = row.get('title') or ''
                study_provenance['doi'] = row.get('doi') or ''
                study_provenance['pmid'] = row.get('pmid') or ''
                study_provenance['journal'] = row.get('journal') or ''
                study_provenance['year'] = row.get('year')
                study_provenance['authors'] = row.get('authors') or []
                break
    except Exception as error:
        print(f"API error (/genesets/studies): {error}")

    for exp_name in sorted(seen_experiments):
        meta: Dict[str, Any] = {}
        body_html = ''
        try:
            exp_payload = _api_get(api_url, f'/genesets/{url_quote(study, safe="")}/{url_quote(exp_name, safe="")}') or {}
            meta = exp_payload.get('metadata') or {}
            body_html = _store_markdown(exp_payload.get('body') or '')
        except Exception as error:
            print(f"API error (/genesets/{study}/{exp_name}): {error}")
        # Study-level provenance: first non-empty wins. Every experiment
        # under a study points back at the same paper.
        annotation = meta.get('annotation') or {}
        for key in ('doi', 'pmid', 'journal', 'title'):
            if not study_provenance[key]:
                value = annotation.get(key) or meta.get(key)
                if value:
                    study_provenance[key] = str(value)
        if study_provenance['year'] is None:
            year_raw = meta.get('year') or annotation.get('year')
            if year_raw:
                try:
                    study_provenance['year'] = int(str(year_raw)[:4])
                except ValueError:
                    pass
        if not study_provenance['authors']:
            authors = meta.get('authors') or annotation.get('authors')
            if isinstance(authors, list) and authors:
                study_provenance['authors'] = [str(a) for a in authors]
        experiments.append({
            'name': exp_name,
            'display_name': meta.get('name') or exp_name,
            'description': meta.get('description') or '',
            'organism': meta.get('organism') or '',
            'celltypes': meta.get('celltypes') or [],
            'method': meta.get('method') or '',
            'parent_dataset': meta.get('parent_dataset'),
            'body_html': body_html,
            'genesets': seen_experiments[exp_name],
            'n_genesets': len(seen_experiments[exp_name]),
        })

    # Aggregate distinct organisms across experiments for a study-level pill
    # cluster in the header. Preserve first-seen order (experiments are already
    # alphabetised above) and pair each with its Hs/Mm abbrev for the pill.
    organisms: List[Dict[str, str]] = []
    seen_orgs: set = set()
    for exp in experiments:
        raw = (exp.get('organism') or '').strip()
        if not raw:
            continue
        key = raw.lower()
        if key in seen_orgs:
            continue
        seen_orgs.add(key)
        organisms.append({
            'full': raw,
            'abbrev': _ORGANISM_ABBREV.get(key, raw[:2].capitalize()),
        })

    dataset_annotations = _build_dataset_annotations(api_url)
    return templates.TemplateResponse(request, "geneset_study.html", {
        "study": study,
        "experiments": experiments,
        "organisms": organisms,
        "provenance": study_provenance,
        "dataset_annotations": dataset_annotations,
    })


# ── Paper library: cards, link reasons, paper page, library page ────────────
#
# Everything comes from ant-serve's library endpoints (2.39+). There are no
# per-paper access rules (2.41): everyone who can sign in sees the whole
# library. The web side only renders what it gets and stays quiet (no
# section) when the library is absent or the call fails.

_PAPER_ROLE_ORDER = {'source': 0, 'reanalysis': 1, 'method': 2, 'related': 3, 'background': 4}
_PAPER_ROLE_BADGE = {'source': 'Source', 'reanalysis': 'Reanalysis', 'method': 'Method',
                     'related': 'Related', 'background': 'Background'}
# What each role means (same wording as GET /papers/upload/requirements).
_PAPER_ROLE_HELP = {
    'source': 'the data in anthive come from this paper',
    'reanalysis': 'the paper reanalyses data that are in anthive',
    'method': 'a method used on anthive data',
    'related': 'related to a dataset in anthive, not its source',
    'background': 'of interest to the lab, not linked to any dataset (the default)',
}
_PREPRINT_TYPES = {'online', 'unpublished', 'preprint', 'misc'}


def _paper_reason(role: str, entrytype: str = '', scope: str = 'dataset') -> str:
    """Plain-language sentence saying why a paper is linked to a dataset or
    collection."""
    what = {'collection': 'this collection', 'datasets': 'these datasets'}.get(scope, 'this dataset')
    role = (role or '').lower()
    if role == 'source':
        return f"Source of {what}: the data come from this paper."
    if role == 'reanalysis':
        return f"Reanalysis: this paper analyses the data of {what} again."
    if role == 'method':
        return f"Method used: a protocol or tool used to produce or process {what}."
    if role == 'related':
        if (entrytype or '').lower() in _PREPRINT_TYPES:
            return "Related: a preprint of a closely related study, not the source of these data."
        return "Related: a closely related study, not the source of these data."
    if role == 'background':
        return "Background reading on the topic of these data."
    return f"Linked to {what}."


def _surname(author: str) -> str:
    author = (author or '').strip()
    if ',' in author:
        return author.split(',', 1)[0].strip()
    return author.split()[-1] if author else ''


def _paper_citation_line(paper: Dict) -> str:
    """'Lee et al., Nature Genetics, 2026' from a library paper record."""
    authors = [a for a in _as_list(paper.get('authors')) if a]
    first = _surname(paper.get('first_author') or (authors[0] if authors else ''))
    if len(authors) == 2:
        who = f"{first} and {_surname(authors[1])}"
    elif len(authors) > 2:
        who = f"{first} et al."
    else:
        who = first
    parts = [p for p in (who, paper.get('journal') or '', str(paper.get('year') or '')) if p]
    return ', '.join(parts) or paper.get('citation') or paper.get('citekey') or ''


def _paper_card(paper: Dict, scope: str = 'dataset') -> Dict:
    """Template-ready view of one paper linked to a dataset or collection."""
    citekey = paper.get('citekey') or ''
    role = (paper.get('link_role') or paper.get('role') or '').lower()
    drafts = set(_as_list(paper.get('draft_fields')))
    doi = (paper.get('doi') or '').strip()
    pmid = str(paper.get('pmid') or '').strip()
    key = url_quote(citekey, safe='')
    return {
        'citekey': citekey,
        'title': paper.get('title') or citekey,
        'citation_line': _paper_citation_line(paper),
        'url': f"/papers/{key}",
        'role': role,
        'badge': _PAPER_ROLE_BADGE.get(role, role.capitalize() or 'Linked'),
        'reason': _paper_reason(role, paper.get('entrytype') or '', scope),
        'doi': doi,
        'doi_url': f"https://doi.org/{doi}" if doi else '',
        'pmid': pmid,
        'pmid_url': f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else '',
        'pdf_url': f"/api/papers/{key}/file" if paper.get('has_pdf') else '',
        'bib_url': f"/api/papers/{key}.bib",
        'summary': (paper.get('summary') or '').strip(),
        'summary_draft': 'anthive_summary' in drafts,
        'year': paper.get('year'),
    }


def _year_int(card: Dict) -> int:
    year = str(card.get('year') or '')
    return int(year) if year.isdigit() else 0


def _sort_paper_cards(cards: List[Dict]) -> List[Dict]:
    return sorted(cards, key=lambda c: (_PAPER_ROLE_ORDER.get(c['role'], 9), -_year_int(c), c['citekey']))


# ── Facet effects (donor-level facet tests, API /facet-tests) ─────────────────
#
# Rendered in two places from one partial (_facet_effects.html): inside the
# dataset page's Facets card (per facet, the strata of this dataset) and on
# /facets/{name} ("Effects across datasets", one row per dataset x stratum).
# These helpers only turn API payloads into display fields.

# Tested facets whose column is not 'ant_<name>': the sex of the grafted cells' donor line is ant_sex.
_TEST_FACET_COLUMN = {'graft_sex': 'ant_sex'}

_FACET_TEST_LABELS = {
    'sex': 'Sex',
    'graft_sex': 'Sex of grafted cells (donor line)',
    'host_sex': 'Sex of host mouse',
    'disease': 'Disease',
    'apoe4_carrier': 'APOE e4 carrier',
    'apoe4_dose': 'APOE e4 dose',
    'braak': 'Braak stage',
    'braak_threshold': 'Braak stage III or higher',
    'age': 'Age, not adjusted for pathology',
    'age_adjusted': 'Age, adjusted for pathology',
    'app_nlgf': 'App NL-G-F host',
}

# Tested variants of one facet column: the page of ``ant_<first>`` shows all of them
# (the later ones are sensitivity or twin analyses with no column of their own).
_FACET_VARIANTS = {
    'sex': [('sex', 'donor, post-mortem tissue'), ('graft_sex', 'donor line of grafted cells, xenografts')],
    'age': [('age', 'not adjusted for pathology'), ('age_adjusted', 'adjusted for pathology')],
    'braak': [('braak', 'trend per stage'), ('braak_threshold', 'stage III or higher vs lower')],
    'apoe4_carrier': [('apoe4_carrier', 'carrier vs non-carrier'), ('apoe4_dose', 'per e4 allele')],
}

_FACET_VARIANT_NOTES = {
    'sex': 'Sex of the donor in post-mortem tissue: male against female donors.',
    'graft_sex': ('Xenografts: sex of the donor line of the grafted human cells (ant_sex), one value per mouse. Not the sex of the '
                  'host mouse (ant_host_sex). Refused where a mouse carries several lines (villages).'),
    'age': ('Age, not adjusted for pathology: the straight-line trend per decade of age at death, in donors of 60 years and older. '
            'Age and AD pathology go together in every brain bank, so this result partly re-detects pathology; read it next to the adjusted twin.'),
    'age_adjusted': ('Age, adjusted for pathology: the same trend with Braak stage (else pathologic AD) in the model. '
                     'The gene rows say whether an age effect persists after that adjustment.'),
    'braak': 'Braak stage: the straight-line trend per stage (0 to VI), adjusted for sex and, where known, age and post-mortem interval.',
    'braak_threshold': 'Sensitivity analysis of the Braak trend: Braak stage III or higher against II or lower.',
    'apoe4_carrier': 'APOE e4 carrier: any e4 allele against none (e2 carriers pooled with e3/e3).',
    'apoe4_dose': 'Sensitivity analysis of the carrier contrast: the change per e4 allele (0, 1 or 2 alleles).',
}

# Facets tested on a numeric axis (trend per unit) rather than between two groups.
_NUMERIC_TEST_FACETS = frozenset({'braak', 'age', 'age_adjusted', 'apoe4_dose'})

# What a test variant without a column of its own was derived from (dataset Facets tab).
_FACET_DERIVED_NOTES = {
    'ant_age_adjusted': 'the age test with a pathology term in the model (Braak stage, else pathologic AD)',
    'ant_braak_threshold': 'Braak stage III or higher against II or lower, from ant_braak',
    'ant_apoe4_dose': 'the number of e4 alleles (0, 1, 2), from ant_apoe',
    'ant_apoe4_carrier': 'any e4 allele in ant_apoe',
}

_FACET_SCOPE_LABELS = {
    'human_postmortem': 'human post-mortem',
    'xenograft_human_in_mouse': 'human cells in mouse hosts (xenograft)',
    'in_vitro': 'in vitro cultures',
}
_FACET_SCOPE_ORDER = ('human_postmortem', 'xenograft_human_in_mouse', 'in_vitro')
_FACET_SCOPES_TESTED = ('human_postmortem', 'xenograft_human_in_mouse')

_CONTROL_BASIS_TEXT = {
    'humanised_app_host': 'humanised-App host (App hu/hu)',
    'wild_type_host': 'wild-type host',
    'wild_type': 'wild-type host',
}

# p-value floors by replicate unit: (replicates per group, replicates of a trend); lib/facet_rules.py
_P_VALUE_FLOORS = {'donor': (5, 10), 'animal': (3, 6), 'sample': (3, 6)}


def _facet_scope_label(scope: Optional[str]) -> str:
    """Plain name of a facet scope; unknown names are shown with underscores replaced."""
    return _FACET_SCOPE_LABELS.get(str(scope or ''), str(scope or '').replace('_', ' '))


def _facet_test_label(column_or_name: Optional[str]) -> str:
    """Plain label of a tested facet given as ``ant_age`` or ``age``."""
    name = str(column_or_name or '')
    name = name[4:] if name.startswith('ant_') else name
    return _FACET_TEST_LABELS.get(name, name.replace('_', ' '))


def _facet_scope_options(scopes: Any, current: Optional[str]) -> List[Dict[str, Any]]:
    """Scope selector entries from the ``scopes`` list of ``GET /facets/{name}``.

    Entries are ``{scope, label, n_datasets, n_cells, current, tested}`` in display order; the
    pseudo scope ``none`` (datasets outside every scope) is dropped.
    """
    by_scope: Dict[str, Dict[str, Any]] = {}
    for item in scopes or []:
        row = item if isinstance(item, dict) else {'scope': item}
        name = str(row.get('scope') or '')
        if name and name != 'none':
            by_scope[name] = row
    ordered = [name for name in _FACET_SCOPE_ORDER if name in by_scope] + \
        sorted(name for name in by_scope if name not in _FACET_SCOPE_ORDER)
    return [{'scope': name, 'label': _facet_scope_label(name), 'n_datasets': by_scope[name].get('n_datasets'),
             'n_cells': by_scope[name].get('n_cells'), 'current': name == current,
             'tested': name in _FACET_SCOPES_TESTED} for name in ordered]


templates.env.globals['facet_scope_label'] = _facet_scope_label
templates.env.globals['facet_test_label'] = _facet_test_label
templates.env.globals['facet_derived_note'] = lambda column: _FACET_DERIVED_NOTES.get(str(column), 'see the model details')
templates.env.globals['facet_scope_order'] = _FACET_SCOPE_ORDER
templates.env.globals['facet_control_basis'] = lambda value: _CONTROL_BASIS_TEXT.get(str(value), str(value).replace('_', ' '))


_METHOD_LABELS = {
    ('cell_mean', 'geneset'): 'cell mean, scanpy score',
    ('cell_mean', 'ucell'): 'cell mean, UCell',
    ('pseudobulk', 'gene_list'): 'pseudobulk',
}


def _facet_contrast_label(unit: Dict[str, Any]) -> str:
    """Plain contrast wording: the test level first, the reference second."""
    facet = unit.get('facet')
    if facet == 'braak':
        return 'trend per Braak stage'
    if facet == 'braak_threshold':
        return 'Braak stage III or higher vs II or lower'
    if facet in ('age', 'age_adjusted'):
        return 'trend per decade of age' + (', adjusted for pathology' if facet == 'age_adjusted'
                                            else ', not adjusted for pathology')
    if facet == 'apoe4_dose':
        return 'trend per APOE e4 allele'
    if facet == 'app_nlgf':
        return 'App NL-G-F vs control'
    test, ref = unit.get('level_test'), unit.get('level_ref')
    if test and ref:
        return f'{test} vs {ref}'
    return unit.get('contrast') or ''


def _replicate_noun(unit: Dict[str, Any], plural: bool = True) -> str:
    """'donors', 'animals' or 'samples' for the replicate unit of a unit (donors when unknown)."""
    noun = {'animal': 'animal', 'sample': 'sample'}.get(str(unit.get('replicate_unit') or ''), 'donor')
    return noun + ('s' if plural else '')


def _fx_donors_text(unit: Dict[str, Any]) -> str:
    counts = unit.get('level_counts') or {}
    noun = _replicate_noun(unit)
    facet = unit.get('facet')
    if facet in _NUMERIC_TEST_FACETS:
        n_donors = unit.get('n_donors') or counts.get('n_donors') or 0
        low = counts.get('braak_min', counts.get('value_min'))
        high = counts.get('braak_max', counts.get('value_max'))
        what = {'braak': 'stages', 'apoe4_dose': 'e4 alleles'}.get(facet, 'age')
        span = ''
        if low is not None and high is not None:
            low_text, high_text = (f'{low:.0f}', f'{high:.0f}') if facet in ('age', 'age_adjusted') else (f'{low:g}', f'{high:g}')
            span = f', {what} {low_text} to {high_text}'
        return f'{n_donors} {noun}{span}'
    if unit.get('n_donors_ref') is not None and unit.get('n_donors_test') is not None:
        return f"{unit.get('level_test')} {unit['n_donors_test']}, {unit.get('level_ref')} {unit['n_donors_ref']}"
    return ', '.join(f'{level} {n}' for level, n in counts.items())


def _floor_text(unit: Dict[str, Any]) -> str:
    """How many replicates the p-value floor of this unit asks for, in words ('donors need 5 per group')."""
    per_level, numeric = _P_VALUE_FLOORS.get(str(unit.get('replicate_unit') or 'donor'), _P_VALUE_FLOORS['donor'])
    noun = _replicate_noun(unit)
    if unit.get('facet') in _NUMERIC_TEST_FACETS:
        return f'{noun} need {numeric} for a trend'
    return f'{noun} need {per_level} per group'


def _fx_stratum(unit: Dict[str, Any]) -> str:
    """Design stratum of a unit ('line=3A21', 'timepoint=6m'), from ``design_subset`` or the ``@`` part of the cell type source."""
    subset = unit.get('design_subset')
    if subset:
        return str(subset)
    source = str(unit.get('celltype_source') or '')
    return source.split('@', 1)[1] if '@' in source else ''


def _fx_pills(unit: Dict[str, Any]) -> List[Tuple[str, str, str, str]]:
    """Flag pills of one unit as (label, css class, one-sentence tooltip, glossary slug)."""
    flags = unit.get('flags') or {}
    pills: List[Tuple[str, str, str, str]] = []
    level, replicate = unit.get('analysis_level'), unit.get('replicate_unit')
    if level == 'cell':
        pills.append(('cell-level, descriptive only', 'warn',
                      (unit.get('analysis_level_reason') or unit.get('reason') or 'Too few replicates for a test')
                      + '; the numbers describe cells, so there is no p or q value.', 'descriptive-only'))
    elif level == 'below_floor':
        pills.append((f'descriptive: below the p-value floor ({_floor_text(unit)})', 'warn',
                      (unit.get('analysis_level_reason') or 'Fewer replicates than the p-value floor')
                      + '. The estimate is shown without p, q or interval and the unit is not counted towards replication.',
                      'p-value-floor'))
    elif level == 'replicate':
        pills.append((f'replicate level ({replicate})' if replicate else 'replicate level', 'info',
                      f'Tested with one value per {replicate or "replicate"}, not per cell.', 'analysis-level'))
    if unit.get('pooled'):
        pills.append(('pooled', 'info',
                      'Several files of one cohort were combined per donor, so the cohort counts once.',
                      'pooled-unit'))
    if unit.get('overlap_unknown'):
        pills.append(('donor overlap not checked', 'warn',
                      'It is not known whether this cohort shares donors with another, which would inflate agreement.',
                      'donor-overlap'))
    if unit.get('is_secondary'):
        pills.append(('reanalysis, not counted', 'warn',
                      'A reanalysis of cells another dataset serves; shown but never counted.', 'cohort'))
    if flags.get('descriptive_only') and level != 'below_floor':
        pills.append(('descriptive only', 'warn',
                      'Too few donors in a group for a p or q value; the estimate is shown for orientation.',
                      'descriptive-only'))
    if flags.get('small_sample') and level == 'replicate':
        pills.append(('small sample', 'info',
                      'Fewer than 5 replicates in a group (10 for a trend): tested, but with little power.',
                      'small-cohorts'))
    if unit.get('inflated'):
        lam = unit.get('lambda_gc')
        pills.append((f'inflated, lambda {lam:.2f}' if isinstance(lam, (int, float)) else 'inflated', 'warn',
                      'Many genes shift together (lambda above 1.3): often a batch, depth or composition difference '
                      'rather than biology. Read the p values with care.', 'lambda'))
    dropped = unit.get('covariates_dropped') or []
    if dropped:
        pills.append((f'covariates dropped ({len(dropped)})', 'info',
                      'Left out of the model to keep the test: ' + '; '.join(str(item) for item in dropped), 'covariates'))
    if unit.get('control_basis'):
        pills.append((f"control: {_CONTROL_BASIS_TEXT.get(str(unit['control_basis']), str(unit['control_basis']).replace('_', ' '))}",
                      'info', 'What the control animals of this comparison are.', 'app-nlgf'))
    stratum = _fx_stratum(unit)
    if stratum and unit.get('facet') == 'app_nlgf':
        pills.append((f"stratum {stratum.replace('|', ', ')}", 'info',
                      'Animals are compared within one grafted line and timepoint, never across them.', 'app-nlgf'))
    if unit.get('age_top_coded'):
        pills.append(('ages top-coded', 'warn',
                      f"Ages above {unit['age_top_coded']} are recorded as {unit['age_top_coded']}, which flattens the oldest donors."
                      if not isinstance(unit['age_top_coded'], bool) else
                      'Ages above a ceiling are recorded as the ceiling, which flattens the oldest donors.', 'age-twins'))
    discordant = unit.get('n_sex_discordant')
    if isinstance(discordant, int) and discordant > 0:
        pills.append((f"{discordant} of {unit.get('n_sex_checked')} sex labels disagree", 'warn',
                      'XIST and Y-linked expression contradict the recorded sex of these donors.', 'sex-check'))
    if flags.get('provisional'):
        pills.append(('provisional', 'warn',
                      'What counts as control still differs between studies, so these results may change.',
                      'disease-basis'))
    if flags.get('composition_flag'):
        pvalue = flags.get('composition_p')
        ptext = f' (p = {pvalue:.2g})' if isinstance(pvalue, (int, float)) else ''
        pills.append(('composition', 'warn',
                      f"The share of this cell type among each donor's cells changes with the facet{ptext}, "
                      'so the effect may be a shift in which cells were captured.', 'composition'))
    if flags.get('batch_confounded'):
        pills.append(('batch confounded', 'warn',
                      'The facet cannot be separated from batch, so batch was left out of the model.',
                      'covariates'))
    if flags.get('batch_used'):
        pills.append(('batch adjusted', 'info', 'A donor-level batch column was included in the model.',
                      'covariates'))
    if unit.get('dataset_changed'):
        pills.append(('data changed', 'warn',
                      'The dataset changed after this test was run; the result describes the earlier version.',
                      'facet'))
    return pills


def _fx_model_view(model: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact model line plus the detail rows for the disclosure."""
    model = model or {}
    parts, details = [], []
    stratum = model.get('stratum') or {}
    details.append(('Stratum', f"{stratum.get('cell_type', 'not recorded')}: "
                               f"{stratum.get('description', 'not recorded')}"))
    details.append(('Facet term', model.get('facet_term') or 'not recorded'))
    donors = model.get('donors') or {}
    per_level = donors.get('per_level')
    if isinstance(per_level, dict):
        per_level = ', '.join(f'{k} {v}' for k, v in per_level.items())
    details.append(('Donors used', f"{per_level or 'not recorded'}; analysed {donors.get('n_analysed', 'not recorded')}, "
                                   f"left out for a missing covariate {donors.get('n_dropped_missing_covariate', 'not recorded')}; "
                                   f"at least {donors.get('min_cells_per_donor', 'not recorded')} cells per donor in the stratum, "
                                   f"at least {donors.get('min_donors_per_level', 'not recorded')} donors per level"))
    details.append(('Descriptive-only rule', model.get('descriptive_only_rule') or 'not recorded'))
    for kind, label in (('genes', 'Genes'), ('modules', 'Modules')):
        part = model.get(kind)
        if not part:
            continue
        method_short = 'limma-voom' if kind == 'genes' else (
            f"OLS + {part['n_permutations']:,} permutations" if isinstance(part.get('n_permutations'), int)
            else 'OLS + permutations')
        parts.append(f"{part.get('formula')} ({method_short})")
        unit_of_analysis = part.get('unit_of_analysis')
        if isinstance(unit_of_analysis, dict):
            unit_of_analysis = ' | '.join(f'{k}: {v}' for k, v in unit_of_analysis.items())
        covariates = '; '.join(f"{c['name']} {c['status']} ({c['reason']})" for c in part.get('covariates') or [])
        versions = part.get('versions')
        if isinstance(versions, dict):
            versions = ', '.join(f'{k} {v}' for k, v in versions.items())
        details.append((f'{label}: unit of analysis', unit_of_analysis or 'not recorded'))
        details.append((f'{label}: formula', part.get('formula') or 'not recorded'))
        details.append((f'{label}: covariates', covariates or 'not recorded'))
        details.append((f'{label}: method', part.get('method') or 'not recorded'))
        details.append((f'{label}: multiple testing', part.get('multiple_testing') or 'not recorded'))
        details.append((f'{label}: run', f"{part.get('tool')}, seed {part.get('seed')}, run {part.get('run_date')}; "
                                         f"{versions or 'versions not recorded'}"))
    return {'line': '; '.join(parts) or 'not recorded', 'details': details}


_DISEASE_BASIS_TEXT = {
    'braak_cerad': 'AD vs control: pathologic (Braak x CERAD)',
    'nia_reagan': 'AD vs control: pathologic (NIA-Reagan)',
    'adnc': 'AD vs control: pathologic (ADNC)',
    'clinical_dx': 'AD vs control: clinical diagnosis',
    'author_dx': 'AD vs control: author diagnosis',
}
_REPLICATE_UNITS = ('donor', 'animal', 'sample', 'none')


def _disease_basis_text(basis: Optional[str]) -> str:
    """Plain wording of a ``disease_basis`` value; empty when none is recorded."""
    if not basis:
        return ''
    return _DISEASE_BASIS_TEXT.get(str(basis), f'AD vs control: {basis}')


def _replicate_view(*sources: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Replicate unit and disease basis of a dataset for display.

    Each key takes the first non-empty value over ``sources`` (dataset info
    first, then the facet-test summary), so a declared value wins over a
    value copied onto the test units. None when no source names a unit.
    """
    def first(key: str) -> Optional[Any]:
        for source in sources:
            if isinstance(source, dict) and source.get(key):
                return source[key]
        return None
    unit, column, basis, disease = (first('replicate_unit'), first('replicate_column'),
                                    first('replicate_basis'), first('disease_basis'))
    if not unit and not disease:
        return None
    if unit == 'none':
        text = 'none: cell-level only'
    elif unit and column:
        text = f'{unit} ({column})'
    else:
        text = str(unit or '')
    return {
        'unit': unit, 'column': column, 'basis': basis,
        'text': text + (', inferred' if unit and basis == 'inferred' else ''),
        'disease_basis': disease, 'disease_text': _disease_basis_text(disease),
    }


def _fx_model_view_with_qc(unit: Dict[str, Any]) -> Dict[str, Any]:
    """Model line and detail rows of a unit, plus its quality and design rows (inflation, dropped covariates, control, stratum)."""
    view = _fx_model_view(unit.get('model'))
    details = view['details']
    if isinstance(unit.get('lambda_gc'), (int, float)):
        text = f"lambda {unit['lambda_gc']:.2f}" + (' (inflated: above 1.3)' if unit.get('inflated') else ' (calibrated)')
        if isinstance(unit.get('df_total_median'), (int, float)):
            text += f"; median residual degrees of freedom {unit['df_total_median']:.1f}"
        details.append(('Calibration', text))
    if unit.get('covariates_dropped'):
        details.append(('Covariates dropped', '; '.join(str(item) for item in unit['covariates_dropped'])))
    if unit.get('control_basis'):
        details.append(('Control', _CONTROL_BASIS_TEXT.get(str(unit['control_basis']), str(unit['control_basis']).replace('_', ' '))))
    stratum = _fx_stratum(unit)
    if stratum:
        details.append(('Design stratum', stratum.replace('|', ', ')))
    if unit.get('age_top_coded'):
        details.append(('Age ceiling', f"ages above {unit['age_top_coded']} are recorded as {unit['age_top_coded']}"
                        if not isinstance(unit['age_top_coded'], bool) else 'ages above a ceiling are recorded as the ceiling'))
    return view


def _fx_unit_view(unit: Dict[str, Any], index: int, db_id: str = '', title: str = '',
                  pool_members: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    modules = [{**m, 'label': _METHOD_LABELS.get((m.get('method'), m.get('source')),
                                                  f"{m.get('method')}, {m.get('source')}")}
               for m in unit.get('modules') or []]
    return {
        **unit,
        'db_id': db_id or unit.get('db_id') or '',
        'title': title or unit.get('title') or '',
        'facet_label': _FACET_TEST_LABELS.get(unit.get('facet'), unit.get('facet')),
        'contrast_label': _facet_contrast_label(unit),
        'donors_text': _fx_donors_text(unit),
        'pills': _fx_pills(unit),
        'modules_view': modules,
        'model_view': _fx_model_view_with_qc(unit),
        'unit_id': f'fx-{index}',
        # a cell-level or below-floor unit has no test, whatever its flags say
        'no_test': unit.get('analysis_level') in ('cell', 'below_floor')
                   or bool((unit.get('flags') or {}).get('descriptive_only')),
        'is_below_floor': unit.get('analysis_level') == 'below_floor',
        'floor_text': _floor_text(unit),
        'stratum': _fx_stratum(unit).replace('|', ', '),
        'is_pool': str(db_id or unit.get('db_id') or '').startswith('pool:'),
        'pool_members_list': (pool_members or {}).get(db_id or unit.get('db_id') or '') or [],
        'disease_basis_text': _disease_basis_text(unit.get('disease_basis')),
    }


_FX_SYSTEM_REASONS = {
    'xenograft': 'a xenograft with too few host animals per group in any cell type for a test',
    'bulk_tissue': 'bulk tissue: about one observation per sample, no cell types to test within',
    'in_vitro_2d': 'an in vitro culture: there is no donor-level group to compare',
    'in_vitro_3d': 'an in vitro culture: there is no donor-level group to compare',
    'organoid': 'an organoid culture: there is no donor-level group to compare',
    'chimera': 'a chimera with too few host animals per group in any cell type for a test',
}

_FX_EXCLUDED_PREFIX = 'excluded from the facet layer:'
_FX_MOUSE_ONLY = ('mouse-only dataset', 'organism not human (mouse)')


def _fx_exclusion_text(reason: Optional[str]) -> Optional[str]:
    """Plain sentence why a dataset is outside the facet layer on purpose, or None when it is not.

    Covers the served reasons of the facet tool: ``excluded from the facet layer: ...`` (spatial and
    proteomics data, metacell sets and sets set aside in the dataset ``.md``) and pure mouse datasets.
    """
    text = (reason or '').strip()
    if text.startswith(_FX_MOUSE_ONLY):
        return ('This is a pure mouse dataset. The facet analysis covers human cells only (post-mortem tissue, and '
                'human cells grafted into mouse hosts); mouse datasets keep their columns for browsing and plotting '
                'but have no facet tests and no replication.')
    if not text.startswith(_FX_EXCLUDED_PREFIX):
        return None
    detail = text[len(_FX_EXCLUDED_PREFIX):].strip()
    spatial = re.match(r'spatial technology \(([^)]*)\)', detail)
    if spatial or detail.startswith('experimental_system spatial'):
        platform = f' ({spatial.group(1)})' if spatial else ''
        return (f'This is spatial data{platform}. A spot or bin is not a single cell of one cell type, so there is no '
                'per-donor profile of a cell type to compare and no facet analysis.')
    if detail.startswith('proteomics'):
        return ('This is proteomics, not single-cell expression: there are no cells to group by cell type and donor, '
                'so there is no facet analysis.')
    if detail.startswith('metacell'):
        return (f'This set is left out of the facet analysis on purpose: {detail}. Metacells are aggregates, so '
                'they cannot be counted as donors or cells.')
    return f'This set is left out of the facet analysis on purpose: {detail}.'


def _fx_reason_text(status: Optional[str], reason: Optional[str]) -> str:
    """Plain-language reason why a dataset has no facet tests.

    Translates the eligibility reasons of the facet tool (as served by
    ``/databases/{id}/facet-tests``); unknown reasons are quoted verbatim.
    """
    text = (reason or '').strip()
    excluded = _fx_exclusion_text(text)
    if excluded:
        return excluded[0].lower() + excluded[1:].rstrip('.')
    if status == 'not_run' and not text.startswith(('experimental_system', 'organism', 'secondary')):
        return 'no facet test has been run on this dataset yet'
    system = re.match(r'experimental_system\s+(\S+)', text)
    if system:
        known = _FX_SYSTEM_REASONS.get(system.group(1))
        return f'this dataset is {known}' if known else f'experimental system {system.group(1)}, which is not tested'
    if text.startswith('secondary'):
        return ('this dataset is a reanalysis of cells another dataset serves; facets are tested on the primary data '
                'only, so the effects are shown there')
    organism = re.match(r'organism not human \((.*)\)', text)
    if organism:
        return f'organism {organism.group(1)}: the facet analysis covers human cells only'
    donors = re.match(r'(\d+) donors? \(< (\d+)\)', text)
    if donors:
        return f'only {donors.group(1)} donors; at least {donors.group(2)} are needed'
    if 'no raw counts layer' in text:
        return 'no raw counts layer is served, which the donor pseudobulk needs'
    if 'no ant_donor' in text:
        return 'no donor column is mapped (ant_donor), so no donor-level test is possible'
    if 'enough donors per level' in text:
        return ('no combination of facet and cell type had enough donors per level (at least 3 replicates in each level, '
                'at least 4 in total); some facets may have no levels at all in this dataset')
    return text or 'no reason was recorded'


# Dataset Facet > Gene matrix (2026-10-13): facet rows in this order, cell type columns in the order of the gene page
# Facet DE matrix (``V.GROUPS`` in _views.html), so microglia sits in the same place.
_FXG_FACET_ORDER = ('sex', 'disease', 'braak', 'braak_threshold', 'age', 'age_adjusted', 'apoe4_carrier', 'apoe4_dose',
                    'app_nlgf', 'graft_sex', 'host_sex')
_FXG_GROUP_ORDER = ('microglia', 'astrocyte', 'oligodendrocyte', 'oligodendrocyte precursor cell', 'endothelial cell',
                    'excitatory neuron', 'inhibitory neuron', 'perivascular macrophage')


def _fxg_short_reason(unit: Dict[str, Any]) -> str:
    """A few words why a facet x cell type unit has no test ('too few donors', 'one value only', ...)."""
    reason = str(unit.get('reason') or unit.get('analysis_level_reason') or '')
    noun = 'animals' if str(unit.get('replicate_unit') or '') in ('animal', 'host') or \
        unit.get('facet_scope') == 'xenograft_human_in_mouse' else 'donors'
    counts = [int(n) for n in re.findall(r'=(\d+)', reason)]
    distinct = re.search(r'(\d+) replicates / (\d+) distinct values', reason)
    if reason.startswith('level with <'):
        return 'one value only' if counts and min(counts) == 0 else f'too few {noun}'
    if distinct:
        return 'one value only' if int(distinct.group(2)) <= 1 else f'too few {noun}'
    if 'no pathology covariate' in reason:
        return 'no pathology data'
    if 'too few replicates' in reason:
        return f'too few {noun}'
    if 'not recorded' in reason:
        return 'not recorded'
    if 'mixed per animal' in reason:
        return 'mixed per animal'
    if 'excluded' in reason:
        return 'excluded'
    return 'not tested'


def _fxg_level(count: int) -> int:
    """Colour step of a matrix cell from its number of genes at q < 0.05 (0 to 4)."""
    if count <= 0:
        return 0
    return 1 if count < 10 else 2 if count < 100 else 3 if count < 1000 else 4


def _facet_gene_matrix(summary: Dict[str, Any], method: Optional[str] = None,
                       source: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Facet x cell type matrix of one dataset's results, for the dataset Facet > Gene and Facet > GS sub-tabs.

    Without ``method`` the cells count genes at q < 0.05 (``genes``); with ``method`` / ``source`` they count the
    gene sets of that variant that are significant by the replication rule (``modules[].n_q05``: q_param when the
    residual df is at least 30, else q_perm). Rows are the facets with at least one tested or descriptive unit;
    facets with no test in any cell type are listed in ``untested_rows`` with a short reason. A cell carries the
    count split by direction (``n_up`` / ``n_down`` from the API, null on servers before 2.45), or the reason
    there is no test.
    """
    units = [u for u in summary.get('units') or [] if isinstance(u, dict) and u.get('facet')]
    if not any(u.get('tested') for u in units):
        return None
    group_rank = {name: i for i, name in enumerate(_FXG_GROUP_ORDER)}
    other_rank = {name: i for i, name in enumerate(celltype_groups.groups())}
    columns: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for unit in units:
        key = (str(unit.get('cell_type')), str(unit.get('celltype_source') or ''))
        if key not in columns:
            group = celltype_groups.group_of(unit.get('cell_type'))
            stratum = _fx_stratum(unit).replace('|', ', ')
            columns[key] = {'cell_type': key[0], 'celltype_source': key[1], 'group': group, 'stratum': stratum,
                            'sort': (0, group_rank[group]) if group in group_rank
                            else (1, other_rank.get(group, 999), key[0].lower()),
                            'key': f'{key[0]}|{key[1]}'}
    ordered_columns = sorted(columns.values(), key=lambda c: (c['sort'], c['cell_type'].lower(), c['stratum']))
    facet_rank = {name: i for i, name in enumerate(_FXG_FACET_ORDER)}
    by_facet: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}
    for unit in units:
        by_facet.setdefault(str(unit['facet']), {})[(str(unit.get('cell_type')), str(unit.get('celltype_source') or ''))] = unit
    rows, untested_rows = [], []
    for facet in sorted(by_facet, key=lambda name: (facet_rank.get(name, 99), name)):
        cells = []
        has_result = False
        for column in ordered_columns:
            unit = by_facet[facet].get((column['cell_type'], column['celltype_source']))
            if unit is None:
                cells.append({'state': 'none'})
                continue
            no_test = unit.get('analysis_level') in ('cell', 'below_floor') or bool((unit.get('flags') or {}).get('descriptive_only'))
            if method:
                entry = next((m for m in unit.get('modules') or []
                              if m.get('method') == method and m.get('source') == source), None)
                genes = ({'n_q05': entry.get('n_q05') if entry.get('n_q05') is not None else entry.get('n_q05_perm'),
                          'n_up': entry.get('n_up'), 'n_down': entry.get('n_down'), 'n_tested': entry.get('n_modules')}
                         if entry else {})
            else:
                genes = unit.get('genes') or {}
            if unit.get('tested') and not no_test and method and not genes:
                cells.append({'state': 'nt', 'short': 'no gene sets', 'title': 'This variant was not run for this cell type.'})
                continue
            if unit.get('tested') and not no_test and genes:
                has_result = True
                count = int(genes.get('n_q05') or 0)
                cells.append({'state': 'tested', 'n': count, 'n_up': genes.get('n_up'), 'n_down': genes.get('n_down'),
                              'n_tested': genes.get('n_tested'), 'level': _fxg_level(count),
                              'facet': facet, 'cell_type': column['cell_type'],
                              'celltype_source': column['celltype_source'],
                              'contrast': _facet_contrast_label(unit), 'donors': _fx_donors_text(unit),
                              'level_ref': unit.get('level_ref'), 'level_test': unit.get('level_test')})
            elif unit.get('tested'):
                has_result = True
                cells.append({'state': 'descriptive', 'short': 'descriptive only',
                              'title': f'Below the p-value floor ({_floor_text(unit)}): the estimate has no p or q value.'})
            else:
                cells.append({'state': 'nt', 'short': _fxg_short_reason(unit),
                              'title': str(unit.get('reason') or unit.get('analysis_level_reason') or 'not tested')})
        label = _FACET_TEST_LABELS.get(facet, facet.replace('_', ' '))
        if has_result:
            rows.append({'facet': facet, 'label': label, 'cells': cells})
        else:
            shorts = sorted({c['short'] for c in cells if c.get('short')})
            untested_rows.append({'facet': facet, 'label': label, 'reason': ', '.join(shorts) or 'not tested'})
    return {'columns': ordered_columns, 'rows': rows, 'untested_rows': untested_rows, 'method': method, 'source': source,
            'has_direction': any(c.get('n_up') is not None for r in rows for c in r['cells'] if c['state'] == 'tested')}


# Gene set variants of the Facet > GS matrix, in the order of the selector; the default is the first one the
# dataset has (pseudobulk where counts exist, else the scanpy cell mean).
_FXG_MODULE_VARIANTS = (('pseudobulk', 'gene_list', 'pseudobulk'), ('cell_mean', 'geneset', 'cell mean (scanpy score)'),
                        ('cell_mean', 'ucell', 'cell mean (UCell)'))


def _facet_module_matrices(summary: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One gene set matrix per module variant the dataset has (``_FXG_MODULE_VARIANTS``), plus the default variant."""
    present = {(m.get('method'), m.get('source')) for u in summary.get('units') or [] for m in u.get('modules') or []}
    variants = []
    for method, source, label in _FXG_MODULE_VARIANTS:
        if (method, source) not in present:
            continue
        matrix = _facet_gene_matrix(summary, method, source)
        if matrix and matrix['rows']:
            variants.append({'method': method, 'source': source, 'label': label, 'key': f'{method}-{source}',
                             'matrix': matrix})
    return {'variants': variants, 'default': variants[0]['key']} if variants else None


# Facet label panel groups (2026-10-13): structural columns define the unit of the analysis (cell type, donor,
# tissue, author clusters); covariates are adjusted for but never tested themselves.
_STRUCTURAL_FACETS = frozenset({'ant_cell_type', 'ant_donor', 'ant_donor_uid', 'ant_tissue'})
_COVARIATE_FACETS = {'ant_pmi': 'used as a covariate (post-mortem interval), not tested itself'}


def _facet_groups(facets: List[Dict[str, Any]], facet_tests: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Split a dataset's facets into the three groups of the Facet label panel.

    ``tested``: facets with at least one tested unit. ``untested``: present but not tested, each with a short
    ``not_tested_reason`` (one value only, too few donors, a covariate, not analysed yet). ``structural``: the
    columns that define the unit (cell type, donor, donor uid, tissue, author clusters). ``extra``: tested facets
    without a column of their own (derived by the test). ``n_listed`` (the badge) counts tested, extra and untested.
    """
    by_facet = (facet_tests or {}).get('by_facet') or {}
    tested, untested, structural = [], [], []
    names = set()
    for facet in facets:
        name = str(facet.get('facet') or '')
        names.add(name)
        if name in _STRUCTURAL_FACETS or name.endswith('_author_cluster'):
            structural.append(facet)
            continue
        slot = by_facet.get(name) or {}
        if slot.get('tested'):
            tested.append(facet)
            continue
        if name in _COVARIATE_FACETS:
            reason = _COVARIATE_FACETS[name]
        elif slot.get('untested'):
            reason = ', '.join(sorted({_fxg_short_reason(item) for item in slot['untested']}))
        elif facet.get('hidden_by_config'):
            reason = 'not analysed yet (the facet definition is under review)'
        else:
            reason = 'no facet test for this column'
        untested.append({**facet, 'not_tested_reason': reason})
    extra = [col for col, slot in by_facet.items() if slot.get('tested') and col not in names]
    return {'tested': tested, 'untested': untested, 'structural': structural, 'extra': extra,
            'n_listed': len(tested) + len(extra) + len(untested)}


def _facet_tests_view(summary: Optional[Dict[str, Any]], db_id: str = '') -> Optional[Dict[str, Any]]:
    """Dataset-page data for the facet effects, grouped by facet column.

    None when the API could not answer (older ant-serve, error).
    """
    if not isinstance(summary, dict) or 'status' not in summary:
        return None
    by_facet: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    index = 0
    for unit in summary.get('units') or []:
        column = _TEST_FACET_COLUMN.get(str(unit.get('facet')), 'ant_' + str(unit.get('facet')))
        slot = by_facet.setdefault(column, {'tested': [], 'untested': [], 'scope': unit.get('facet_scope')})
        if unit.get('tested'):
            slot['tested'].append(_fx_unit_view({**unit, 'dataset_changed': summary.get('dataset_changed')},
                                                index, db_id=db_id))
            index += 1
        else:
            slot['untested'].append({'cell_type': unit.get('cell_type'), 'reason': unit.get('reason'),
                                     'analysis_level': unit.get('analysis_level'),
                                     'analysis_level_label': unit.get('analysis_level_label')})
    exclusion = _fx_exclusion_text(summary.get('reason')) if summary.get('status') != 'tested' else None
    return {
        'status': summary.get('status'),
        'reason': summary.get('reason'),
        'reason_text': _fx_reason_text(summary.get('status'), summary.get('reason')),
        'excluded': exclusion is not None,
        'excluded_text': exclusion,
        'facet_scope': summary.get('facet_scope') if summary.get('n_units') else None,
        'dataset_changed': bool(summary.get('dataset_changed')),
        'by_facet': by_facet,
        'matrix': _facet_gene_matrix(summary),
        'module_matrices': _facet_module_matrices(summary),
        'n_units_tested': summary.get('n_units_tested') or 0,
        'cohort': summary.get('cohort') or None,
        # the summary names the unit; older servers only carry it on the units
        'replicate_source': {key: next((src[key] for src in [summary, *(summary.get('units') or [])]
                                        if src.get(key)), None)
                             for key in ('replicate_unit', 'replicate_column', 'replicate_basis',
                                         'disease_basis')},
        # permutation count of the module run (run manifest); None when unknown
        'n_permutations': ((summary.get('runs') or {}).get('modules') or {}).get('n_permutations')
                          if isinstance(((summary.get('runs') or {}).get('modules') or {}).get('n_permutations'), int)
                          else None,
    }


def _dataset_facet_tests(api_url: str, db_id: str) -> Optional[Dict[str, Any]]:
    """Facet effects of one dataset; None when the API cannot answer."""
    try:
        return _facet_tests_view(_api_get(api_url, f'/databases/{db_id}/facet-tests'), db_id=db_id)
    except Exception:
        return None


def _pool_members(api_url: str) -> Dict[str, List[str]]:
    """Member datasets of every donor-pooled unit (``pool:<id>``), from the cohort table.

    Empty when the API cannot answer: a pooled unit then has no member list.
    """
    try:
        payload = _api_get(api_url, '/facets/cohorts') or {}
    except Exception:
        return {}
    return {str(row.get('db_id')): list(row.get('pool_members') or [])
            for row in payload.get('datasets') or []
            if str(row.get('db_id') or '').startswith('pool:')}


def _facet_tests_across(api_url: str, facet_name: str, scope: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Rows for the "Effects across datasets" section of /facets/{name};
    None when the facet is not tested or the API cannot answer. ``scope`` names one
    facet scope (None lets the API choose the default of the facet)."""
    try:
        payload = _api_get(api_url, f"/facets/{url_quote(facet_name, safe='')}/tests"
                           + (f'?scope={scope}' if scope else ''), timeout=90)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    pool_members = _pool_members(api_url)
    rows = [_fx_unit_view({**row, 'facet': payload.get('facet')}, index, db_id=row.get('db_id', ''),
                          title=row.get('title') or '', pool_members=pool_members)
            for index, row in enumerate(payload.get('rows') or [])]
    return {
        'facet': payload.get('facet'),
        'scope': payload.get('scope') or scope,
        'rows': rows,
        'n_datasets_tested': payload.get('n_datasets_tested') or 0,
        'not_tested': payload.get('not_tested') or [],
        'skipped_unavailable': skipped_ids(payload),
    }


_facets_visible_cfg: list = []     # [list] once read from anthive.yaml


def _facets_visible() -> List[str]:
    """Configured visible facets ([] = all). Same setting ant-serve reads."""
    if not _facets_visible_cfg:
        try:
            from config import get_facets_visible, load_config  # noqa: PLC0415
            _facets_visible_cfg.append(get_facets_visible(load_config()))
        except Exception:  # config unavailable (tests import this module bare)
            _facets_visible_cfg.append([])
    return list(_facets_visible_cfg[0])


def _dataset_papers(api_url: str, db_id: str, scope: str = 'dataset') -> List[Dict]:
    """Paper cards for one dataset, source papers first; [] when the library is
    off, the dataset has no papers or the API errors."""
    try:
        payload = _api_get(api_url, f'/databases/{db_id}/papers') or {}
    except Exception:
        return []
    papers = payload.get('papers') if isinstance(payload, dict) else None
    return _sort_paper_cards([_paper_card(p, scope) for p in papers or [] if p.get('citekey')])


def _collection_papers(api_url: str, group_id: str, file_ids: List[str]) -> List[Dict]:
    """Papers across a collection's datasets, deduplicated; each card notes how
    many of the collection's datasets it is linked to."""
    by_key: Dict[str, Dict] = {}
    counts: Dict[str, int] = defaultdict(int)
    for file_id in file_ids:
        for card in _dataset_papers(api_url, f"{group_id}/{file_id}", scope='collection'):
            counts[card['citekey']] += 1
            current = by_key.get(card['citekey'])
            if current is None or _PAPER_ROLE_ORDER.get(card['role'], 9) < _PAPER_ROLE_ORDER.get(current['role'], 9):
                by_key[card['citekey']] = card
    for key, card in by_key.items():
        card['n_linked'] = counts[key]
        card['n_total'] = len(file_ids)
    return _sort_paper_cards(list(by_key.values()))


# Related-paper grouping on the paper page: the first matching kind wins.
_RELATION_GROUPS = [
    ('explicit', 'Same study (versions, preprints, follow-ups)'),
    ('cohort', 'Same cohort'),
    ('method', 'Same method'),
    ('author', 'Shared authors'),
    ('celltype', 'Same cell type, tissue or disease'),
    ('tissue', 'Same cell type, tissue or disease'),
    ('disease', 'Same cell type, tissue or disease'),
    ('cites', 'Citations'),
    ('cited_by', 'Citations'),
]
_EXPLICIT_WORDS = {'version': 'another version of the same study',
                   'samecohort': 'uses the same cohort',
                   'extends': 'builds on or extends this work',
                   'reanalysis': 'reanalyses the same data',
                   'comment': 'a comment on this work'}


def _relation_reason(kind: str, evidence: Any) -> str:
    items = [str(e) for e in _as_list(evidence) if str(e).strip()]
    if kind == 'explicit':
        return '; '.join(_EXPLICIT_WORDS.get(i.lower(), i) for i in items) or 'explicitly related'
    if kind == 'cohort':
        return f"both use the {', '.join(items)} cohort{'s' if len(items) > 1 else ''}"
    if kind == 'author':
        names = [_surname(n) for n in items]
        shown = ', '.join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else '')
        return f"shared author{'s' if len(names) > 1 else ''}: {shown}"
    if kind in ('celltype', 'tissue', 'disease', 'method'):
        label = {'celltype': 'cell type', 'tissue': 'tissue', 'disease': 'disease',
                 'method': 'method'}[kind]
        return f"same {label}: {', '.join(items)}"
    if kind == 'cites':
        return 'this paper cites it'
    if kind == 'cited_by':
        return 'it cites this paper'
    return kind


def _related_groups(related: List[Dict]) -> List[Dict]:
    """Group related papers by their strongest kind of relation; every entry
    keeps all its reasons."""
    order = [kind for kind, _ in _RELATION_GROUPS]
    titles = dict(_RELATION_GROUPS)
    groups: Dict[str, List[Dict]] = {}
    for item in related or []:
        relations = [r for r in item.get('relations') or [] if r.get('kind')]
        kinds = [r['kind'] for r in relations]
        primary = next((k for k in order if k in kinds), None)
        if not item.get('citekey') or primary is None:
            continue
        ranked = sorted(relations, key=lambda r: order.index(r['kind']) if r['kind'] in order else 99)
        groups.setdefault(titles[primary], []).append({
            'citekey': item['citekey'],
            'url': f"/papers/{url_quote(item['citekey'], safe='')}",
            'title': item.get('title') or item['citekey'],
            'citation': item.get('citation') or '',
            'reasons': [_relation_reason(r['kind'], r.get('evidence')) for r in ranked],
        })
    out: List[Dict] = []
    for _kind, heading in _RELATION_GROUPS:
        if heading in groups and all(g['heading'] != heading for g in out):
            out.append({'heading': heading, 'papers': groups[heading]})
    return out


def _dataset_titles(api_url: str) -> Dict[str, str]:
    try:
        return {db['id']: (db.get('title') or db.get('file_id') or db['id'])
                for db in _all_databases(api_url) if db.get('id')}
    except Exception:
        return {}


# Top-nav "library" link: shown only when the API reports papers. Probed in a
# background thread and cached so page renders never wait on the API.
_LIBRARY_TTL_OK = 120.0
_LIBRARY_TTL_FAIL = 30.0
_library_state: Dict[str, Any] = {'available': False, 'checked': 0.0, 'refreshing': False}
_library_lock = threading.Lock()


def _refresh_library_available(api_url: str) -> None:
    available = False
    try:
        status = _api_get(api_url, '/library/status') or {}
        available = int(status.get('papers') or 0) > 0
    except Exception:
        pass
    with _library_lock:
        _library_state.update(available=available, checked=time.monotonic(), refreshing=False)


def _library_available(request: Request) -> bool:
    now = time.monotonic()
    with _library_lock:
        ttl = _LIBRARY_TTL_OK if _library_state['available'] else _LIBRARY_TTL_FAIL
        start = now - _library_state['checked'] > ttl and not _library_state['refreshing']
        if start:
            _library_state['refreshing'] = True
        available = _library_state['available']
    if start:
        try:
            threading.Thread(target=_refresh_library_available,
                             args=(request.app.state.api_url,), daemon=True).start()
        except Exception:
            with _library_lock:
                _library_state['refreshing'] = False
    return available


templates.env.globals['library_available'] = _library_available


_TOPIC_FIELDS = [('celltypes', 'Cell types', 'anthive_celltypes'),
                 ('tissues', 'Tissues', 'anthive_tissues'),
                 ('diseases', 'Diseases', 'anthive_diseases'),
                 ('organisms', 'Organisms', 'anthive_organisms'),
                 ('methods', 'Methods', 'anthive_methods'),
                 ('cohorts', 'Cohorts', 'anthive_cohorts')]


@router.get("/papers/{citekey}", response_class=HTMLResponse)
def paper_view(request: Request, citekey: str):
    api_url = _api_url(request)
    try:
        record = _api_get(api_url, f'/papers/{url_quote(citekey, safe="")}')
    except Exception:
        record = None
    if not isinstance(record, dict) or not record.get('citekey'):
        return _error_page(request, f"Paper '{citekey}' not found", 404)
    card = _paper_card(record)
    drafts = set(_as_list(record.get('draft_fields')))
    topics = [{'label': label, 'vals': _as_list(record.get(key)), 'draft': field in drafts}
              for key, label, field in _TOPIC_FIELDS if _as_list(record.get(key))]
    titles = _dataset_titles(api_url)
    linked: Dict[str, List[Dict]] = {}
    for link in record.get('datasets') or []:
        db_id = link.get('db_id') or ''
        if '/' not in db_id:
            continue
        group_id, file_id = db_id.split('/', 1)
        linked.setdefault((link.get('role') or '').lower(), []).append({
            'db_id': db_id, 'title': titles.get(db_id, db_id),
            'url': f"/browse/{url_quote(group_id, safe='')}/{url_quote(file_id, safe='')}",
        })
    linked_groups = [{'role': role,
                      'badge': _PAPER_ROLE_BADGE.get(role, role.capitalize() or 'Linked'),
                      'reason': _paper_reason(role, record.get('entrytype') or '', 'datasets'),
                      'datasets': items}
                     for role, items in sorted(linked.items(),
                                               key=lambda kv: _PAPER_ROLE_ORDER.get(kv[0], 9))]
    notes = (record.get('notes') or '').strip()
    notes_html = ''
    if notes and 'no notes yet' not in notes.lower():
        notes_html = _store_markdown(notes)
    abstract = ((record.get('fields') or {}).get('abstract') or record.get('abstract') or '').strip()
    own_role = str(record.get('role') or 'background').lower()
    fields = record.get('fields') or {}
    return templates.TemplateResponse(request, "paper.html", {
        "paper": card,
        "record": record,
        "doc_type": fields.get('type') or '',
        "own_role": own_role,
        "own_role_badge": _PAPER_ROLE_BADGE.get(own_role, own_role.capitalize()),
        "own_role_help": _PAPER_ROLE_HELP.get(own_role, ''),
        "authors": [a for a in _as_list(record.get('authors')) if a],
        "abstract": abstract,
        "topics": topics,
        "topics_draft": any(t['draft'] for t in topics),
        "linked_groups": linked_groups,
        "related_groups": _related_groups(record.get('related') or []),
        "notes_html": notes_html,
    })


@router.get("/library", response_class=HTMLResponse)
def library_view(request: Request):
    error = None
    try:
        payload = _api_get(_api_url(request), '/papers') or {}
        papers = payload.get('papers') if isinstance(payload, dict) else None
        papers = papers or []
    except Exception:
        papers, error = [], "The paper library is not available on this site."
    rows = []
    for paper in papers:
        if not paper.get('citekey'):
            continue
        card = _paper_card(paper)
        cohorts = [str(c) for c in _as_list(paper.get('cohorts'))]
        celltypes = [str(c) for c in _as_list(paper.get('celltypes'))]
        searchable = [card['title'], card['citation_line'], card['citekey'], card['doi'],
                      ' '.join(str(a) for a in _as_list(paper.get('authors'))),
                      ' '.join(cohorts), ' '.join(celltypes)]
        for key in ('tissues', 'diseases', 'methods', 'organisms'):
            searchable.append(' '.join(str(v) for v in _as_list(paper.get(key))))
        rows.append({**card, 'cohorts': cohorts, 'celltypes': celltypes,
                     'n_datasets': paper.get('n_datasets') or 0,
                     'search': _fold_text(' '.join(s for s in searchable if s))})
    rows.sort(key=lambda r: (-_year_int(r), r['citekey']))
    return templates.TemplateResponse(request, "library.html", {
        "rows": rows,
        "years": sorted({str(r['year']) for r in rows if r.get('year')}, reverse=True),
        "cohorts": sorted({c for r in rows for c in r['cohorts']}, key=str.lower),
        "celltypes": sorted({c for r in rows for c in r['celltypes']}, key=str.lower),
        "roles": [(role, _PAPER_ROLE_BADGE[role]) for role in _PAPER_ROLE_ORDER
                  if any(r['role'] == role for r in rows)],
        "error": error,
    })
