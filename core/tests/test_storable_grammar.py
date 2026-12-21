"""A picture is kept as its format's grammar defines it (task 18ed24d1).

Three rounds of checks each found another whole chunk that no decoder draws
and that was stored for its label. These cases hold the walk to the grammar
rather than to a list of the chunks found so far."""

from __future__ import annotations

import io
import itertools
import struct

import _image_fixtures as fx
import pytest
from _apng_fixtures import (
    BLUE,
    CLEAR,
    EXIF,
    GREEN,
    MAX_PIXELS,
    STILL,
    chunk,
    control,
    count,
    frame,
    pixels,
    png,
)
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable


def _store(data: bytes) -> bytes:
    return bytes(make_storable(data, max_pixels=MAX_PIXELS))


def _played(data: bytes) -> list[bytes]:
    with Image.open(io.BytesIO(data)) as im:
        skipped = int(bool(getattr(im, "default_image", False)))
        frames = []
        for index in range(skipped, getattr(im, "n_frames", 1)):
            im.seek(index)
            im.load()
            frames.append(im.convert("RGBA").tobytes())
    return frames


OPS = [dispose << 8 | blend for dispose, blend in itertools.product((0, 1, 2), (0, 1))]


@pytest.mark.parametrize("first", OPS)
@pytest.mark.parametrize("second", OPS)
def test_a_rotated_animation_plays_the_same_with_and_without_a_default_picture(
    first: int, second: int
) -> None:
    """Every disposal and blend of the first two frames of three. The oracle
    is the same animation whose first frame is the picture itself."""
    last = pixels(GREEN, 3, 2)
    apart = png(
        count(3), STILL, control(0, ops=first), frame(1, pixels(CLEAR)),
        control(2, 2, 2, ops=second), frame(3, pixels(BLUE, 2, 2)),
        control(4, 3, 2, ops=1), frame(5, last), orientation=6,
    )  # fmt: skip
    plain = png(
        count(3), control(0, ops=first), chunk(b"IDAT", pixels(CLEAR)),
        control(1, 2, 2, ops=second), frame(2, pixels(BLUE, 2, 2)),
        control(3, 3, 2, ops=1), frame(4, last), orientation=6,
    )  # fmt: skip
    got = _store(apart)
    assert _played(got) == _played(_store(plain))
    with Image.open(io.BytesIO(got)) as im:  # what a still reader shows
        im.load()
        assert im.convert("RGB").getpixel((0, 0)) == (255, 0, 0)


def test_a_well_formed_animation_is_stored_as_it_came() -> None:
    for chunks in (
        [control(0), STILL, control(1), frame(2, pixels(BLUE))],
        [STILL, control(0), frame(1, pixels(BLUE)), control(2), frame(3, pixels(GREEN))],
    ):
        source = png(count(2), *chunks)
        assert _store(source) == source


@pytest.mark.parametrize(
    ("name", "colour_type", "payload"),
    [(b"tRNS", 2, EXIF), (b"tRNS", 6, b"\x00" * 6), (b"bKGD", 6, EXIF), (b"sBIT", 6, EXIF)],
)
def test_an_ancillary_chunk_of_another_length_goes(
    name: bytes, colour_type: int, payload: bytes
) -> None:
    data = pixels((255, 0, 0, 255) if colour_type == 6 else (255, 0, 0))
    source = png(chunk(name, payload), chunk(b"IDAT", data), colour_type=colour_type)
    assert name not in _store(source)


@pytest.mark.parametrize(
    "chunks",
    [
        [count(3), control(0), STILL, control(1), frame(2, pixels(BLUE))],  # one too few
        [count(2), control(0), STILL, control(1)],  # a frame without pixels
        [count(1), control(0, 4, 4), STILL],  # a first frame that is not the picture
        [count(2), control(0), STILL, control(1, 9, 9), frame(2, pixels(BLUE, 9, 9))],
        [count(1), STILL, frame(0, pixels(BLUE)), control(1), frame(2, pixels(BLUE))],
    ],
)
def test_an_animation_that_breaks_its_grammar_is_refused(chunks: list[bytes]) -> None:
    with pytest.raises(ImageRefused):
        _store(png(*chunks))


def test_a_jpeg_table_after_the_last_scan_goes() -> None:
    buffer = io.BytesIO()
    fx.two_tone((40, 24)).save(buffer, "JPEG")
    clean = _store(buffer.getvalue())
    # One Huffman table whose symbols are the metadata.
    counts = bytes(15) + bytes([len(EXIF)]) if len(EXIF) < 256 else b""
    assert counts, "the fixture outgrew one table"
    table = b"\x00" + counts + EXIF
    late = b"\xff\xc4" + struct.pack(">H", len(table) + 2) + table
    assert _store(clean[:-2] + late + clean[-2:]) == clean


def test_a_webp_frame_whose_transparency_the_header_denies_is_refused() -> None:
    frames = [Image.new("RGBA", (16, 16), c) for c in ((255, 0, 0, 90), (0, 0, 255, 90))]
    buffer = io.BytesIO()
    frames[0].save(buffer, "WEBP", save_all=True, append_images=frames[1:], quality=50)
    data = bytearray(buffer.getvalue())
    assert b"ALPH" in data
    assert data[12:16] == b"VP8X"
    assert data[20] & 0x10
    _store(bytes(data))
    data[20] &= ~0x10
    with pytest.raises(ImageRefused):
        _store(bytes(data))
