"""Seventh adversarial check of task 18ed24d1, by a verifier that did not
write the round: what the 380-cell inventory of ADR-0111 leaves out.

1. An orientation Pillow reads outside the EXIF block. ``Image.getexif``
   takes the orientation from a PNG text chunk keyed ``Raw profile type
   exif`` (the form older ImageMagick and ExifTool write), and, when the EXIF
   names none, from ``tiff:Orientation`` in an XMP packet (JPEG APP1, PNG
   iTXt ``XML:com.adobe.xmp``, WebP ``XMP ``). Chrome 159 and Firefox 153
   draw each of these upright; Pillow 12.2 with ``ImageOps.exif_transpose``
   turns each one. The walk drops the carrier and stores the picture
   upright, so Pillow, one of the three readers ADR-0111 holds the walk to,
   draws the stored file turned otherwise than the upload. The inventory
   refuses the same split of readers where it is in the EXIF block
   (``webp-exif-short-II``: none, none, applies 6: refuse), so the rule the
   round adopted is not applied to these carriers. Measured with
   ``scripts/measure_image_readers.py`` on these cells: "drawn otherwise once
   stored", by Pillow, in all eight; browsers unchanged in all eight.

2. Kept fields of free value the ADR does not name. Its limits name a PNG
   ``pHYs`` and the JFIF density as fields kept whatever their value; 32
   bytes of text placed in a ``cHRM`` (and 24 in an ``mDCV``, 8 in a
   ``cLLI``, 6 in a ``bKGD``, 4 in a ``gAMA`` or a ``cICP``, 3 in an
   ``sBIT``, 6 in the version and flags of a JPEG Adobe segment) are stored
   byte for byte as well.

Seen failing on d88f350b, 2026-12-22: the eight cases of 1 and the eight of 2
fail; the two controls pass.
"""

from __future__ import annotations

import io
import re
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageOps

from mycelium_core.storable import ImageRefused, make_storable

MAX_PIXELS = 50_000_000
ADR = (
    Path(__file__).resolve().parents[2] / "docs/adr/0111-an-image-is-stored-without-its-metadata.md"
)


def _store(source: bytes) -> bytes | None:
    try:
        return bytes(make_storable(source, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return None


def _pillow_size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        return ImageOps.exif_transpose(im).size


# --- builders -----------------------------------------------------------------


def _halves() -> Image.Image:
    im = Image.new("RGB", (16, 8), (255, 0, 0))
    im.paste((0, 0, 255), (8, 0, 16, 8))
    return im


def _jpeg(segments: bytes = b"") -> bytes:
    buffer = io.BytesIO()
    _halves().save(buffer, "JPEG", quality=95)
    data = buffer.getvalue()
    return data[:2] + segments + data[2:]


def _seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _ch(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload))
    )


def _png(before: bytes = b"") -> bytes:
    row = bytes([255, 0, 0]) * 8 + bytes([0, 0, 255]) * 8
    head = _ch(b"IHDR", struct.pack(">IIBBBBB", 16, 8, 8, 2, 0, 0, 0))
    idat = _ch(b"IDAT", zlib.compress((b"\x00" + row) * 8))
    return b"\x89PNG\r\n\x1a\n" + head + before + idat + _ch(b"IEND", b"")


def _riff(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = b"".join(k + struct.pack("<I", len(p)) + p + b"\0" * (len(p) % 2) for k, p in chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def _webp_with_xmp(xmp: bytes) -> bytes:
    buffer = io.BytesIO()
    _halves().save(buffer, "WEBP", lossless=True, exact=True)
    data = buffer.getvalue()
    bitstream = (data[12:16], data[20 : 20 + struct.unpack("<I", data[16:20])[0]])
    vp8x = (
        b"VP8X",
        bytes([0x04, 0, 0, 0]) + (15).to_bytes(3, "little") + (7).to_bytes(3, "little"),
    )
    return _riff([vp8x, bitstream, (b"XMP ", xmp)])


def _tiff(entries: list[tuple[int, int]]) -> bytes:
    body = struct.pack("<H", len(entries)) + b"".join(
        struct.pack("<HHIH", tag, 3, 1, value) + b"\0\0" for tag, value in entries
    )
    return b"II*\x00" + struct.pack("<I", 8) + body + bytes(4)


EXIF_6 = b"Exif\x00\x00" + _tiff([(0x0112, 6)])
EXIF_WITHOUT_ORIENTATION = b"Exif\x00\x00" + _tiff([(0x0131, 1)])
XMP_LABEL = b"http://ns.adobe.com/xap/1.0/\x00"
_RDF = b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
XMP_6 = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">' + _RDF + b"<rdf:Description "
    b'xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="6"/></rdf:RDF></x:xmpmeta>'
)
XMP_6_ELEMENT = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">' + _RDF + b"<rdf:Description "
    b'xmlns:tiff="http://ns.adobe.com/tiff/1.0/"><tiff:Orientation>6</tiff:Orientation>'
    b"</rdf:Description></rdf:RDF></x:xmpmeta>"
)


def _raw_profile(exif: bytes) -> bytes:
    """EXIF as ImageMagick writes it in a PNG text chunk."""
    hexed = exif.hex()
    lines = "\n".join(hexed[i : i + 72] for i in range(0, len(hexed), 72))
    return f"\nexif\n{len(exif):8d}\n{lines}\n".encode()


RAW = _raw_profile(EXIF_6)
TURNED_FOR_PILLOW = {
    "jpeg-xmp-attribute": _jpeg(_seg(0xE1, XMP_LABEL + XMP_6)),
    "jpeg-xmp-element": _jpeg(_seg(0xE1, XMP_LABEL + XMP_6_ELEMENT)),
    "jpeg-exif-without-orientation-then-xmp": _jpeg(
        _seg(0xE1, EXIF_WITHOUT_ORIENTATION) + _seg(0xE1, XMP_LABEL + XMP_6)
    ),
    "png-itxt-xmp": _png(_ch(b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + XMP_6)),
    "png-ztxt-raw-profile-exif": _png(
        _ch(b"zTXt", b"Raw profile type exif\x00\x00" + zlib.compress(RAW))
    ),
    "png-text-raw-profile-exif": _png(_ch(b"tEXt", b"Raw profile type exif\x00" + RAW)),
    "png-itxt-raw-profile-exif": _png(
        _ch(b"iTXt", b"Raw profile type exif\x00\x00\x00\x00\x00" + RAW)
    ),
    "webp-xmp": _webp_with_xmp(XMP_6),
}


@pytest.mark.parametrize("source", TURNED_FOR_PILLOW.values(), ids=TURNED_FOR_PILLOW.keys())
def test_an_orientation_pillow_reads_outside_exif_is_drawn_alike_once_stored(
    source: bytes,
) -> None:
    assert _pillow_size(source) == (8, 16)  # Pillow turns the upload
    stored = _store(source)
    if stored is not None:
        assert _pillow_size(stored) == (8, 16), "Pillow draws the stored file otherwise"


def test_control_the_same_orientation_in_exif_is_turned_for_every_reader() -> None:
    stored = _store(_jpeg(_seg(0xE1, EXIF_6)))
    assert stored is not None
    assert _pillow_size(stored) == (8, 16)


# --- kept fields of free value -------------------------------------------------

TEXT = b"45.0712N7.6868E home-address!!!!"  # 32 bytes a person could have written
assert len(TEXT) == 32


def _limits() -> str:
    text = ADR.read_text(encoding="utf-8")
    start = text.index("What this does not protect against")
    return text[start : text.index("## Alternatives rejected")]


FREE_FIELDS = {
    "cHRM": _png(_ch(b"cHRM", TEXT[:32])),
    "mDCV": _png(_ch(b"mDCV", TEXT[:24])),
    "cLLI": _png(_ch(b"cLLI", TEXT[:8])),
    "bKGD": _png(_ch(b"bKGD", TEXT[:6])),
    "gAMA": _png(_ch(b"gAMA", TEXT[:4])),
    "cICP": _png(_ch(b"cICP", TEXT[:4])),
    "sBIT": _png(_ch(b"sBIT", TEXT[:3])),
    "Adobe": _jpeg(_seg(0xEE, b"Adobe" + TEXT[:6] + b"\x01")),
}


@pytest.mark.parametrize(("name", "source"), FREE_FIELDS.items(), ids=FREE_FIELDS.keys())
def test_a_kept_field_of_free_value_is_named_in_the_limits(name: str, source: bytes) -> None:
    stored = _store(source)
    if stored is None or not any(TEXT[:n] in stored for n in (3, 4)):
        return  # not kept with what it carried: nothing to declare
    assert re.search(rf"\b{name}\b", _limits()), f"{name} keeps free bytes the ADR does not name"


def test_control_the_named_fields_are_found_by_the_same_check() -> None:
    stored = _store(_png(_ch(b"pHYs", TEXT[:9])))
    assert stored is not None and TEXT[:9] in stored
    assert re.search(r"\bpHYs\b", _limits())
    assert re.search(r"\bJFIF\b", _limits())
