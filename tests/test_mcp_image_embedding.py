"""ant-mcp embeds PNG figures as an MCP image block by default; X-Image-Output: url opts out."""
import ast
import asyncio
import base64
import contextvars
from pathlib import Path

import pytest
from mcp.types import ImageContent, TextContent

MCP_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-mcp'
NAMES = ('_client_displays_images', '_EMBEDDABLE_MIME', '_MAX_EMBED_BYTES', '_LINK_ONLY_VALUES',
         '_wants_inline_images', '_plot_content', '_ImageCapabilityMiddleware')


def _defined_name(node):
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
        return node.name
    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


@pytest.fixture(scope='module')
def mcp_helpers():
    tree = ast.parse(MCP_PATH.read_text())
    body = [node for node in tree.body if _defined_name(node) in NAMES]
    assert {_defined_name(node) for node in body} == set(NAMES)
    namespace = {'base64': base64, 'contextvars': contextvars, 'TextContent': TextContent,
                 'ImageContent': ImageContent}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(MCP_PATH), 'exec'), namespace)
    return namespace


@pytest.mark.parametrize('header, embed', [
    ('', True), ('inline', True), ('true', True), ('anything', True),
    ('url', False), ('URL', False), ('link', False), ('false', False), ('no', False), (' none ', False),
])
def test_header_decides_embedding_and_absent_header_embeds(mcp_helpers, header, embed):
    assert mcp_helpers['_wants_inline_images'](header) is embed


def test_middleware_without_header_embeds_and_url_header_does_not(mcp_helpers):
    seen = []

    async def app(scope, receive, send):
        seen.append(mcp_helpers['_client_displays_images'].get())

    middleware = mcp_helpers['_ImageCapabilityMiddleware'](app)
    asyncio.run(middleware({'type': 'http', 'headers': []}, None, None))
    asyncio.run(middleware({'type': 'http', 'headers': [(b'X-Image-Output', b'url')]}, None, None))
    assert seen == [True, False]
    assert mcp_helpers['_client_displays_images'].get() is True   # the default outside a request (stdio)


def test_png_is_embedded_with_link_and_caption(mcp_helpers):
    result = mcp_helpers['_plot_content'](b'\x89PNGdata', 'png', 'https://x.org/plots/a.html', 'A caption', True)
    text, image = result
    assert isinstance(text, TextContent) and isinstance(image, ImageContent)
    assert text.text == 'View online: https://x.org/plots/a.html\n\nA caption'
    assert image.mime_type == 'image/png' and base64.b64decode(image.data) == b'\x89PNGdata'


@pytest.mark.parametrize('fmt', ['svg', 'pdf'])
def test_svg_and_pdf_stay_a_link(mcp_helpers, fmt):
    assert mcp_helpers['_plot_content'](b'data', fmt, 'https://x.org/p', '', True) == 'https://x.org/p'


def test_opt_out_and_oversized_images_stay_a_link(mcp_helpers):
    plot_content = mcp_helpers['_plot_content']
    assert plot_content(b'png', 'png', 'https://x.org/p', '', False) == 'https://x.org/p'
    too_big = b'0' * (mcp_helpers['_MAX_EMBED_BYTES'] + 1)
    assert plot_content(too_big, 'png', 'https://x.org/p', '', True) == 'https://x.org/p'


def test_data_uri_fallback_is_not_repeated_in_the_text(mcp_helpers):
    text, _image = mcp_helpers['_plot_content'](b'png', 'png', 'data:image/png;base64,cG5n', 'cap', True)
    assert text.text == 'cap'
