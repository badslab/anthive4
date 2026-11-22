"""Artefact previews open an image only with the decoder its name promises (GitLab #104).

``Image.open`` picks the plugin from the content, so a depositor's
``figure.png`` that is really a BMP (or FlashPix, ...) reached that decoder
on the watcher. ``_make_preview`` now passes ``formats=[...]`` from the file
ending; another format raises (the caller records a warning).
"""
from __future__ import annotations

import io

import pytest

PIL = pytest.importorskip('PIL')
from PIL import Image  # noqa: E402

import artefact_pipeline  # noqa: E402

make_preview = artefact_pipeline.ArtefactPublisher._make_preview


def _image_bytes(fmt: str) -> bytes:
    buffer = io.BytesIO()
    Image.new('RGB', (40, 30), (200, 10, 10)).save(buffer, format=fmt)
    return buffer.getvalue()


@pytest.mark.parametrize('name,fmt', [('plot.png', 'PNG'), ('photo.jpg', 'JPEG'), ('photo.jpeg', 'JPEG'),
                                      ('fig.webp', 'WEBP'), ('scan.tif', 'TIFF'), ('scan.tiff', 'TIFF')])
def test_matching_content_gets_a_webp_preview(tmp_path, name, fmt):
    source = tmp_path / name
    source.write_bytes(_image_bytes(fmt))
    suffix, data = make_preview(name, source)
    assert suffix == '.webp'
    assert Image.open(io.BytesIO(data)).format == 'WEBP'


@pytest.mark.parametrize('name,fmt', [('plot.png', 'BMP'), ('plot.png', 'GIF'), ('photo.jpg', 'PNG'),
                                      ('scan.tif', 'BMP')])
def test_other_content_under_an_image_name_is_refused(tmp_path, name, fmt):
    source = tmp_path / name
    source.write_bytes(_image_bytes(fmt))
    with pytest.raises(Exception) as exc:                     # PIL.UnidentifiedImageError
        make_preview(name, source)
    assert 'cannot identify image file' in str(exc.value)


def test_every_preview_ending_maps_to_one_format():
    assert set(artefact_pipeline.PREVIEW_IMAGE_FORMATS.values()) == {'PNG', 'JPEG', 'WEBP', 'TIFF'}
