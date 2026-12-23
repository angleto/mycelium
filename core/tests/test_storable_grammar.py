"""A picture is kept as its format's grammar defines it (task 18ed24d1).

Three rounds of checks each found another whole chunk that no decoder draws
and that was stored for its label. These cases hold the walk to the grammar
rather than to a list of the chunks found so far."""

from __future__ import annotations

import io
import struct

import _image_fixtures as fx
import pytest
from _apng_fixtures import (
    BLUE,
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
    ("kind", "values", "value", "shown"),
    [(3, 1, 6, "turned"), (4, 1, 6, "refused"), (3, 1, 9, "upright"), (3, 1, 0, "upright"),
     (2, 1, 6, "upright"), (3, 2, 6, "refused")],
)  # fmt: skip
def test_the_orientation_is_read_from_its_entry(
    order: str, kind: int, values: int, value: int, shown: str
) -> None:
    """A file is turned only by an entry every reader turns it by: one SHORT
    value from 1 to 8. A LONG, or two values, Chrome and Firefox ignore and
    Pillow applies, so the file is refused; an ASCII entry or a value out of
    range every reader ignores (``*-exif-*`` in ADR-0111's inventory). The
    sixth round turned by a LONG and stored two values upright."""
    packed = struct.pack(order + ("I" if kind == 4 else "Hxx"), value)
    block = _exif([(0x010F, 2, 4, b"abc\x00"), (0x0112, kind, values, packed)], order)
    source = png(chunk(b"eXIf", block), STILL)
    if shown == "refused":
        with pytest.raises(ImageRefused):
            _store(source)
        return
    with Image.open(io.BytesIO(_store(source))) as im:
        assert im.size == ((6, 8) if shown == "turned" else (8, 6))


@pytest.mark.parametrize("length", range(0, 24))
def test_a_cut_exif_block_is_read_as_far_as_it_goes(length: int) -> None:
    """A block cut in its header is one Pillow 12.2 fails on (``exif_transpose``
    raises on 1 to 7 bytes, the browsers draw the file upright), so the file
    is refused: stored without it, Pillow would draw what it could not. Cut
    in its directory, no reader finds the entry; whole, every reader turns it.
    Until the eighth round the walk stored the first case upright, measured
    on d88f350b with Pillow on the upload."""
    whole = _exif([(0x0112, 3, 1, struct.pack("<Hxx", 6))])
    source = png(chunk(b"eXIf", whole[:length]), STILL)
    if 1 <= length < 8:
        with pytest.raises(ImageRefused):
            _store(source)
        return
    with Image.open(io.BytesIO(_store(source))) as im:
        assert im.size == ((6, 8) if length >= 22 else (8, 6))


def _gif() -> bytes:
    frames = [Image.new("P", (16, 16), i) for i in (1, 2)]
    buffer = io.BytesIO()
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=70, loop=3)
    return buffer.getvalue()


def test_a_gif_keeps_the_control_of_each_frame_and_the_loops_players_read() -> None:
    """Of two loop counts after the first frame Chrome applies the last, and
    Firefox and Pillow none: the last stays, in its place. A plain text block
    between a control and its frame goes, and the control stays: every reader
    applies it to the frame (``gif-control-then-plain-text``)."""
    clean = _store(_gif())
    assert clean == _gif()
    loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01GP\x00"
    text = b"\x21\x01\x0c" + bytes(12) + b"\x02hi\x00"
    first = clean.index(b"\x21\xf9")
    crowded = (
        clean[: first + 8] + text + clean[first + 8 : -1] + loop * 2 + b"\x21\xf9\x04GPS!\x00;"
    )
    assert _store(crowded) == clean[:-1] + loop + b";"


def test_two_controls_before_one_frame_are_refused() -> None:
    """Chrome and Firefox apply the last; Pillow merges them, taking the
    transparency of the first that has one (``gif-control-twice``)."""
    clean = _store(_gif())
    first = clean.index(b"\x21\xf9")
    with pytest.raises(ImageRefused):
        _store(clean[:first] + b"\x21\xf9\x04\x01\x05\x00\x01\x00" + clean[first:])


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


def test_the_walk_fails_under_a_pillow_configured_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk asks Pillow what it draws, and the answer stands for a Pillow
    with its defaults; under another configuration it would decide otherwise,
    so it does not decide. Under ``LOAD_TRUNCATED_IMAGES`` Pillow reads a
    zTXt past its limit as empty: the walk stored such a PNG, which it
    refuses under the defaults (``png-text-ztxt-over-1-mb``).

    Seen failing on d88f350b, 2026-12-23: no ``RuntimeError``, the walk
    ran."""
    from PIL import ImageFile, PngImagePlugin

    buffer = io.BytesIO()
    Image.new("L", (1, 1)).save(buffer, "PNG")
    for module, name, value in (
        (ImageFile, "LOAD_TRUNCATED_IMAGES", True),
        (PngImagePlugin, "MAX_TEXT_CHUNK", 1 << 30),
        (PngImagePlugin, "MAX_TEXT_MEMORY", 1 << 30),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, value)
            with pytest.raises(RuntimeError, match="otherwise than its defaults"):
                make_storable(buffer.getvalue(), max_pixels=1_000)
