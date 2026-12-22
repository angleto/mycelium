"""Every upload path of ``test_image_metadata_adversarial`` again, with the
same assertions, on a hostile JPEG the walk stores (task 18ed24d1, seventh
round).

That suite's JPEG carries an XMP APP1 before its Exif APP1, whose
orientation is 6. Firefox reads only the first APP1 and draws it upright;
Chrome and Pillow turn it (``jpeg-exif-after-xmp`` in ADR-0111's
inventory), so since the seventh round it is refused, and its cases stand in
``_adversarial_exceptions.py``. The JPEG here is the same file with that XMP
moved after the Exif: every reader turns it, the walk turns it, and each
path must still store it without a trace of what it carried.
"""

from __future__ import annotations

import io

import pytest
import test_image_metadata_adversarial as hostile  # type: ignore[import-not-found]  # a sibling test module
from PIL import Image
from test_image_metadata_adversarial import (  # type: ignore[import-not-found]  # a sibling
    _streaming_store,
    test_avatar_under_a_lying_type_is_cleaned,
    test_capability_upload_under_a_lying_type_is_cleaned,
    test_invoice_pdf_carries_no_exif_from_the_logo,
    test_mcp_base64_upload_under_a_lying_type_is_cleaned,
    test_multipart_upload_under_a_lying_type_is_cleaned,
    test_streamed_upload_under_a_lying_type_is_cleaned,
)

from mycelium_core.storable import make_storable

__all__ = [
    "_streaming_store",
    "test_avatar_under_a_lying_type_is_cleaned",
    "test_capability_upload_under_a_lying_type_is_cleaned",
    "test_invoice_pdf_carries_no_exif_from_the_logo",
    "test_mcp_base64_upload_under_a_lying_type_is_cleaned",
    "test_multipart_upload_under_a_lying_type_is_cleaned",
    "test_streamed_upload_under_a_lying_type_is_cleaned",
]


def _exif_before_xmp(source: bytes) -> bytes:
    xmp = hostile._seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00" + hostile.XMP)
    if not source[2:].startswith(xmp):
        raise ValueError("the hostile JPEG no longer opens with its XMP")
    rest = source[2 + len(xmp) :]
    exif = rest.index(b"\xff\xe1")
    if rest[exif + 4 : exif + 10] != b"Exif\x00\x00":
        raise ValueError("the hostile JPEG's first APP1 after its XMP is not its Exif")
    end = exif + 2 + int.from_bytes(rest[exif + 2 : exif + 4], "big")
    return source[:2] + rest[:end] + xmp + rest[end:]


STORED_JPEG = _exif_before_xmp(hostile.JPEG)


@pytest.fixture(autouse=True)
def _a_hostile_jpeg_the_walk_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hostile, "JPEG", STORED_JPEG)


def test_the_stored_hostile_jpeg_carries_every_marker_and_is_turned() -> None:
    assert hostile._leaks(STORED_JPEG) == list(hostile.MARKERS)
    assert sorted(STORED_JPEG) == sorted(hostile._hostile_jpeg())
    stored = bytes(make_storable(STORED_JPEG, max_pixels=50_000_000))
    assert hostile._leaks(stored) == []
    with Image.open(io.BytesIO(STORED_JPEG)) as source, Image.open(io.BytesIO(stored)) as im:
        assert im.size == source.size[::-1]
