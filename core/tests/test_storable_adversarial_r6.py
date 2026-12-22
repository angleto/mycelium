"""Sixth check of task 18ed24d1: pieces whose meaning readers resolve by
position, count, length or form, where the walk resolves them one way and a
browser another.

ADR-0111 says a picture that decoders draw differently is refused rather than
changed. Each case below was built here, stored by ``make_storable`` at
ca90e9ec, and drawn by Chrome 159.0.8154.112 and Firefox 153.9.0esr through
an ``<img>`` element (orientation, colour) or ``ImageDecoder`` (loop count,
first frame), on 2026-12-22:

- An RGB or RGBA PNG with a suggested palette and then ``gAMA``: Firefox
  ignores the gamma as out of place (ImageMagick: "gAMA: out of place"),
  Chrome applies it. The walk drops the palette, and Firefox's grey 128
  becomes 186. A rotated palette PNG whose ``gAMA`` follows ``PLTE``: the
  colour chunks are written back before the palette, same change.
- A GIF loop extension Firefox reads and the walk drops: two loop sub-blocks
  in one block (Firefox 3, stored infinite), a sub-block id of 9 (Firefox
  reads ``id & 7``: 3, stored none), a buffering sub-block before the loop
  (Firefox 3, stored none). Chrome reads none of the three as Firefox does.
- A GIF graphic control of five or three bytes: Firefox applies its delay
  and transparency (500 ms, transparent), the walk drops it (100 ms, opaque).
- An orientation the walk applies and neither browser does: a PNG ``eXIf``
  after ``IDAT``, a PNG ``eXIf`` that starts with ``Exif\\0\\0``, an
  orientation entry of type LONG in a PNG or a JPEG, a WebP ``EXIF`` chunk
  (also one written by ``cwebp -metadata exif``). Stored rotated, shown
  upright by both browsers.
- An orientation the browsers disagree on: a JPEG with an XMP APP1 before the
  Exif APP1 (Chrome rotates, Firefox does not; stored rotated), and an APP1
  labelled ``Exif\\0\\xff`` (Chrome rotates, Firefox does not; stored upright).

Every test here fails on ca90e9ec (observed: 15 failed, run of
2026-12-22). A test accepts either correction the ADR allows: the file
refused, or the piece kept where each reader reads it.
"""

from __future__ import annotations

import io
import struct
import zlib

import pytest
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable

MAX_PIXELS = 50_000_000
SIG = b"\x89PNG\r\n\x1a\n"


def chunk(kind: bytes, payload: bytes) -> bytes:
    crc = struct.pack(">I", zlib.crc32(kind + payload))
    return struct.pack(">I", len(payload)) + kind + payload + crc


def chunk_types(data: bytes) -> list[bytes]:
    pos, kinds = 8, []
    while pos < len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        kinds.append(data[pos + 4 : pos + 8])
        pos += 12 + length
    return kinds


def tiff(orientation: int, kind: int = 3) -> bytes:
    value = struct.pack("<HH", orientation, 0) if kind == 3 else struct.pack("<I", orientation)
    entry = struct.pack("<HHI", 0x0112, kind, 1) + value
    return b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 1) + entry + bytes(4)


def _store(data: bytes) -> bytes | None:
    try:
        return bytes(make_storable(data, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return None


# --- PNG colour chunks and the palette ------------------------------------

GAMMA = chunk(b"gAMA", struct.pack(">I", 100000))
SUGGESTED = chunk(b"PLTE", bytes([10, 20, 30]))


def _flat(colour: int, before: bytes) -> bytes:
    pixel = bytes([128, 128, 128]) if colour == 2 else bytes([128, 128, 128, 255])
    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 8, 8, colour, 0, 0, 0))
    rows = (b"\x00" + pixel * 16) * 8
    return SIG + header + before + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _palette(between: bytes) -> bytes:
    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 8, 8, 3, 0, 0, 0))
    rows = (b"\x00" + bytes(16)) * 8
    plte = chunk(b"PLTE", bytes([128, 128, 128]))
    return SIG + header + plte + between + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(_flat(2, SUGGESTED + GAMMA), id="rgb-palette-then-gamma"),
        pytest.param(_flat(6, SUGGESTED + GAMMA), id="rgba-palette-then-gamma"),
        pytest.param(_palette(GAMMA + chunk(b"eXIf", tiff(6))), id="rotated-palette-gamma-after"),
    ],
)
def test_a_colour_chunk_after_the_palette_stays_after_it_or_the_file_is_refused(
    source: bytes,
) -> None:
    """libpng (Firefox) ignores a gAMA after PLTE, Chrome applies it: the
    stored file keeps it behind a palette, or is refused."""
    stored = _store(source)
    if stored is None:
        return
    kinds = chunk_types(stored)
    assert b"gAMA" in kinds, "dropping it changes Chrome"
    assert b"PLTE" in kinds and kinds.index(b"PLTE") < kinds.index(b"gAMA")


# --- GIF loop extensions and graphic controls -------------------------------

NETSCAPE = b"\x21\xff\x0bNETSCAPE2.0"


def _gif(loop_block: bytes, control: bytes | None = None) -> bytes:
    frames = [Image.new("RGB", (20, 10), c) for c in ((255, 0, 0), (0, 0, 255))]
    buffer = io.BytesIO()
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    data = buffer.getvalue()
    at = data.index(NETSCAPE)
    data = data[:at] + loop_block + data[at + 19 :]
    if control is not None:
        first = data.index(b"\x21\xf9\x04")
        data = data[:first] + control + data[first + 8 :]
    return data


@pytest.mark.parametrize(
    "block",
    [
        pytest.param(NETSCAPE + b"\x03\x01\x00\x00\x03\x01\x03\x00\x00", id="two-loops-one-block"),
        pytest.param(NETSCAPE + b"\x03\x09\x03\x00\x00", id="sub-block-id-9"),
        pytest.param(
            NETSCAPE + b"\x05\x02\x00\x00\x00\x00\x03\x01\x03\x00\x00", id="buffering-then-loop"
        ),
    ],
)
def test_a_loop_block_the_players_read_apart_is_refused(block: bytes) -> None:
    """Firefox 153 plays each source 3 more times; Chrome 159 forever (two
    loops) or once (the other two). Stored at ca90e9ec: forever, once, once."""
    assert _store(_gif(block)) is None


@pytest.mark.parametrize(
    "control",
    [
        pytest.param(b"\x21\xf9\x05\x01\x32\x00\xee\x00\x00", id="five-bytes"),
        pytest.param(b"\x21\xf9\x03\x01\x32\x00\x00", id="three-bytes"),
    ],
)
def test_a_graphic_control_of_another_length_is_refused(control: bytes) -> None:
    """Firefox 153 applies a five-byte control (500 ms, the first frame's
    colour transparent) and draws a three-byte one; the walk drops both, and
    the stored first frame is opaque red for 100 ms."""
    plain = _gif(NETSCAPE + b"\x03\x01\x00\x00\x00")
    with Image.open(io.BytesIO(plain)) as im:
        red = im.getpixel((0, 0))  # the index the first frame's pixels name
    index = bytes([red])  # type: ignore[list-item]  # a palette picture's pixel is an int
    source = _gif(NETSCAPE + b"\x03\x01\x00\x00\x00", control.replace(b"\xee", index))
    assert _store(source) is None


# --- Orientation ------------------------------------------------------------


def _halves() -> Image.Image:
    im = Image.new("RGB", (16, 8), (255, 0, 0))
    im.paste((0, 0, 255), (8, 0, 16, 8))
    return im


def _png(before: bytes = b"", after: bytes = b"") -> bytes:
    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 8, 8, 2, 0, 0, 0))
    row = b"\x00" + bytes([255, 0, 0]) * 8 + bytes([0, 0, 255]) * 8
    idat = chunk(b"IDAT", zlib.compress(row * 8))
    return SIG + header + before + idat + after + chunk(b"IEND", b"")


def _jpeg(segments: bytes) -> bytes:
    buffer = io.BytesIO()
    _halves().save(buffer, "JPEG", quality=95)
    data = buffer.getvalue()
    return data[:2] + segments + data[2:]


def _app1(payload: bytes) -> bytes:
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _webp(exif: bytes) -> bytes:
    buffer = io.BytesIO()
    _halves().save(buffer, "WEBP", lossless=True)
    vp8l = buffer.getvalue()[12:]
    size = (15).to_bytes(3, "little") + (7).to_bytes(3, "little")
    vp8x = b"VP8X" + struct.pack("<I", 10) + bytes([0x08, 0, 0, 0]) + size
    pad = b"\x00" if len(exif) % 2 else b""
    body = b"WEBP" + vp8x + vp8l + b"EXIF" + struct.pack("<I", len(exif)) + exif + pad
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(_png(after=chunk(b"eXIf", tiff(6))), id="png-exif-after-idat"),
        pytest.param(_png(chunk(b"eXIf", b"Exif\x00\x00" + tiff(6))), id="png-exif-prefixed"),
        pytest.param(_png(chunk(b"eXIf", tiff(6, kind=4))), id="png-orientation-long"),
        pytest.param(_jpeg(_app1(b"Exif\x00\x00" + tiff(6, kind=4))), id="jpeg-orientation-long"),
        pytest.param(_webp(tiff(6)), id="webp-exif"),
    ],
)
def test_an_orientation_no_browser_applies_is_not_applied(source: bytes) -> None:
    """Chrome 159 and Firefox 153 show each of these 16x8, as it is coded."""
    stored = _store(source)
    if stored is None:
        return
    with Image.open(io.BytesIO(stored)) as im:
        assert im.size == (16, 8)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            _jpeg(
                _app1(b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta/>")
                + _app1(b"Exif\x00\x00" + tiff(6))
            ),
            id="jpeg-xmp-before-exif",
        ),
        pytest.param(_jpeg(_app1(b"Exif\x00\xff" + tiff(6))), id="jpeg-exif-label-00ff"),
    ],
)
def test_an_orientation_the_browsers_disagree_on_is_refused(source: bytes) -> None:
    """Chrome 159 shows these 8x16, Firefox 153 16x8."""
    assert _store(source) is None
