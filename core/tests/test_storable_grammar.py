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
    [(b"tRNS", 6, b"\x00" * 6), (b"bKGD", 6, EXIF), (b"sBIT", 6, EXIF)],
)
def test_an_ancillary_chunk_of_another_length_goes(
    name: bytes, colour_type: int, payload: bytes
) -> None:
    data = pixels((255, 0, 0, 255) if colour_type == 6 else (255, 0, 0))
    source = png(chunk(name, payload), chunk(b"IDAT", data), colour_type=colour_type)
    assert name not in _store(source)


def test_a_transparency_of_another_length_is_refused() -> None:
    """Chrome 159 and Pillow 12.2 apply the first six bytes of a longer tRNS
    in an RGB picture, libpng ignores it: dropping it would change the
    picture for the first two."""
    source = png(chunk(b"tRNS", EXIF), chunk(b"IDAT", pixels((255, 0, 0))), colour_type=2)
    with pytest.raises(ImageRefused):
        _store(source)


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


def _exif(entries: list[tuple[int, int, int, bytes]], order: str = "<") -> bytes:
    head = (b"II*\x00" if order == "<" else b"MM\x00*") + struct.pack(order + "IH", 8, len(entries))
    body = b"".join(struct.pack(order + "HHI", t, k, n) + v for t, k, n, v in entries)
    return head + body + bytes(4)


@pytest.mark.parametrize("order", ["<", ">"])
@pytest.mark.parametrize(
    ("kind", "values", "value", "turned"),
    [(3, 1, 6, True), (4, 1, 6, True), (3, 1, 9, False), (3, 1, 0, False), (2, 1, 6, False),
     (3, 2, 6, False)],
)  # fmt: skip
def test_the_orientation_is_read_from_its_entry(
    order: str, kind: int, values: int, value: int, turned: bool
) -> None:
    packed = struct.pack(order + ("I" if kind == 4 else "Hxx"), value)
    block = _exif([(0x010F, 2, 4, b"abc\x00"), (0x0112, kind, values, packed)], order)
    source = png(chunk(b"eXIf", block), STILL)
    with Image.open(io.BytesIO(_store(source))) as im:
        assert im.size == ((6, 8) if turned else (8, 6))


@pytest.mark.parametrize("length", range(0, 24))
def test_a_cut_exif_block_is_read_as_no_orientation(length: int) -> None:
    whole = _exif([(0x0112, 3, 1, struct.pack("<Hxx", 6))])
    with Image.open(io.BytesIO(_store(png(chunk(b"eXIf", whole[:length]), STILL)))) as im:
        assert im.size == ((6, 8) if length >= 22 else (8, 6))


def _gif() -> bytes:
    frames = [Image.new("P", (16, 16), i) for i in (1, 2)]
    buffer = io.BytesIO()
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=70, loop=3)
    return buffer.getvalue()


def test_a_gif_keeps_one_control_for_each_frame_and_the_loops_players_read() -> None:
    """Of two loop counts after the first frame Chrome applies the last, and
    Firefox and Pillow none: the last stays, in its place."""
    clean = _store(_gif())
    assert clean == _gif()
    control = b"\x21\xf9\x04GPS!\x00"
    loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01GP\x00"
    text = b"\x21\x01\x0c" + bytes(12) + b"\x02hi\x00"
    first = clean.index(b"\x21\xf9")
    crowded = clean[:first] + control * 3 + text + clean[first:-1] + loop * 2 + control + b";"
    assert _store(crowded) == clean[:-1] + loop + b";"


@pytest.mark.parametrize("marker", [b"\xff\xe0\x00\x10JFIF\x00GPS!GPS\x00\x00",
                                    b"\xff\xee\x00\x0eAdobeGPS!GPS"])  # fmt: skip
def test_a_jpeg_label_is_kept_once(marker: bytes) -> None:
    buffer = io.BytesIO()
    fx.two_tone((40, 24)).save(buffer, "JPEG")
    clean = _store(buffer.getvalue())
    stored = _store(clean[:2] + marker * 3 + clean[2:])
    assert stored.count(marker[4:9]) == clean.count(marker[4:9]) == 1 or (
        stored.count(marker) == 1 and clean.count(marker[4:9]) == 0
    )


def _scans(data: bytes) -> list[bytes]:
    """The scans of a JPEG Pillow wrote, each with its header."""
    out = []
    at = data.index(b"\xff\xda")
    while True:
        end = at + 2
        while not (data[end] == 0xFF and data[end + 1] not in (0, *range(0xD0, 0xD8))):
            end += 1
        if data[at + 1] == 0xDA:
            out.append(data[at:end])
        if data[end + 1] == 0xD9:
            return out
        at = end


@pytest.mark.parametrize("progressive", [False, True])
def test_a_jpeg_scan_the_picture_has_no_room_for_is_refused(progressive: bool) -> None:
    buffer = io.BytesIO()
    fx.two_tone((40, 24)).save(buffer, "JPEG", progressive=progressive)
    clean = _store(buffer.getvalue())
    scans = _scans(clean)
    assert len(scans) == (10 if progressive else 1)
    for scan in scans:
        with pytest.raises(ImageRefused):
            _store(clean[:-2] + scan + clean[-2:])
