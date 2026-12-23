"""What the readers of an image read is what the stored image says (task 18ed24d1).

A transparency or a loop count that readers resolve differently is either
kept where each of them reads it or refused, never resolved one way. What the
readers do was measured with Chrome 159 and Firefox 153 (a canvas read and
``ImageDecoder.repetitionCount``), ImageMagick 7.1.1 with libpng 1.6.48,
gif2webp and Pillow 12.2:

- PNG ``tRNS``: two of them, the browsers and libpng apply the first, Pillow
  the last; one after the picture or before the palette, only Pillow; one
  longer than the palette or of the wrong length, Chrome and Pillow and not
  libpng; an empty one followed by a good one, all of them the second.
- GIF loop count: Chrome and gif2webp apply the last in the file, Firefox and
  Pillow the last before the first frame, Pillow only ``NETSCAPE2.0``; a count
  in a five-byte sub-block is read by Firefox and Pillow and not by Chrome, and
  Firefox fails on one of two bytes.

Seen failing on 0f37c9e7: the seven refused PNGs, all stored (the one whose
transparency stands before its palette with an empty ``tRNS``), the two
refused GIFs, stored without their count, and three of the four loop cases;
the transparencies kept, a single loop count after the first frame and the
buffering block passed there too.
"""

from __future__ import annotations

import io
import struct
import zlib

import pytest
from _apng_fixtures import MAX_PIXELS, chunk
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable


def _store(data: bytes) -> bytes:
    return bytes(make_storable(data, max_pixels=MAX_PIXELS))


def _palette_png(*before: bytes, after: bytes = b"", colours: int = 16, depth: int = 8) -> bytes:
    """16x8 pixels naming entries 0 to 15 of a grey palette; ``before`` goes
    after the palette, ``after`` after the picture."""
    header = struct.pack(">IIBBBBB", 16, 8, depth, 3, 0, 0, 0)
    row = bytes(range(16)) if depth == 8 else bytes((2 * i) << 4 | (2 * i + 1) for i in range(8))
    palette = chunk(b"PLTE", bytes(i for i in range(colours) for _ in range(3)))
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + palette + b"".join(before)
        + chunk(b"IDAT", zlib.compress((b"\x00" + row) * 8)) + after + chunk(b"IEND", b"")
    )  # fmt: skip


def _grey_png(transparency: bytes) -> bytes:
    header = struct.pack(">IIBBBBB", 16, 8, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + bytes(16)) * 8)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"tRNS", transparency)
        + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )  # fmt: skip


def _before_palette() -> bytes:
    source = _palette_png()
    at = source.index(b"PLTE") - 4
    return source[:at] + chunk(b"tRNS", bytes(16)) + source[at:]


CLEAR, OPAQUE = chunk(b"tRNS", bytes(16)), chunk(b"tRNS", b"\xff" * 16)


@pytest.mark.parametrize(
    "source",
    [
        _palette_png(OPAQUE, CLEAR),
        _palette_png(chunk(b"tRNS", b""), CLEAR),
        _palette_png(after=CLEAR),
        _before_palette(),
        _palette_png(chunk(b"tRNS", bytes(17)), colours=16),
        _palette_png(chunk(b"tRNS", bytes(17)), colours=256, depth=4),
        _grey_png(bytes(4)),
    ],
    ids=["twice", "empty-then-clear", "after-picture", "before-palette", "longer-than-palette",
         "longer-than-the-depth-names", "grey-of-four-bytes"],
)  # fmt: skip
def test_a_transparency_readers_apply_differently_is_refused(source: bytes) -> None:
    with pytest.raises(ImageRefused):
        _store(source)


@pytest.mark.parametrize(
    "source",
    [
        _palette_png(CLEAR),
        _palette_png(CLEAR, colours=256, depth=4),
        _grey_png(bytes(2)),
    ],
    ids=["palette", "as-long-as-the-depth-names", "grey"],
)
def test_the_transparency_every_reader_applies_is_kept(source: bytes) -> None:
    """The palette past what four bits name is cut, as libpng does; the
    transparency stays as it came."""
    stored = _store(source)
    assert stored.count(b"tRNS") == 1
    assert _transparency(stored) == _transparency(source)


def _transparency(data: bytes) -> bytes:
    at = data.index(b"tRNS") - 4
    return data[at : at + 12 + int.from_bytes(data[at : at + 4], "big")]


def _loop(count: int, label: bytes = b"NETSCAPE2.0") -> bytes:
    return b"\x21\xff\x0b" + label + b"\x03\x01" + struct.pack("<H", count) + b"\x00"


def _gif(before_first: bytes, after_first: bytes = b"") -> bytes:
    frames = [Image.new("RGB", (20, 10), colour) for colour in ((255, 0, 0), (0, 0, 255))]
    buffer = io.BytesIO()
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    data = buffer.getvalue()
    at = data.index(b"\x21\xff\x0bNETSCAPE2.0")
    data = data[:at] + before_first + data[at + 19 :]
    first = data.index(b"\x21\xf9\x04")
    second = data.index(b"\x21\xf9\x04", first + 1)
    return data[:second] + after_first + data[second:]


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        (_gif(_loop(0) + _loop(3)), _gif(_loop(3))),
        (_gif(_loop(3), _loop(0) + _loop(5)), _gif(_loop(3), _loop(5))),
        (_gif(b"", _loop(3)), _gif(b"", _loop(3))),
        (
            _gif(_loop(0) + _loop(1, b"ANIMEXTS1.0") + _loop(3, b"ANIMEXTS1.0")),
            _gif(_loop(0) + _loop(3, b"ANIMEXTS1.0")),
        ),
    ],
    ids=["twice-before", "before-and-twice-after", "after-only", "two-labels"],
)
def test_a_gif_keeps_the_loop_count_each_player_reads(source: bytes, kept: bytes) -> None:
    assert _store(source) == kept


@pytest.mark.parametrize(
    "odd", [b"\x05\x01\x03\x00\xaa\xbb\x00", b"\x02\x01\x03\x00"], ids=["five", "two"]
)
def test_a_loop_count_players_read_differently_is_refused(odd: bytes) -> None:
    with pytest.raises(ImageRefused):
        _store(_gif(_loop(0) + b"\x21\xff\x0bNETSCAPE2.0" + odd))


def test_a_netscape_block_that_is_not_one_loop_count_is_refused() -> None:
    """Firefox reads a loop count from a block Chrome reads none from, and
    Chrome fails on one with no sub-block: a NETSCAPE block other than one
    ``03 01`` sub-block is no structure the walk can keep or drop as every
    reader reads it (``gif-loop-*`` in ADR-0111's inventory)."""
    buffering = b"\x21\xff\x0bNETSCAPE2.0\x05\x02\x00\x10\x00\x00\x00"
    with pytest.raises(ImageRefused):
        _store(_gif(_loop(3) + buffering))
