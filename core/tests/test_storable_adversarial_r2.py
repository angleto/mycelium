"""Second adversarial check of task 18ed24d1, on e72fbb77.

Written by a verifier that did not write the change. Each test here failed on
e72fbb77: they are the defects the check of 21 December 2026 found, next to
the six of ``test_storable_adversarial``. The timing one is a file of 1.5 MB
whose cost grows with the square of its frames: 1, 2 and 4 MB took 14, 85 and 220 s.
"""

from __future__ import annotations

import io
import struct
import time

import _image_fixtures as fx
import pytest
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable

MAX_PIXELS = 50_000_000
EXIF = b"Exif\x00\x00" + fx.build_exif(orientation=1)


def _riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    return fourcc + struct.pack("<I", len(payload)) + payload + b"\x00" * (len(payload) % 2)


def _webp(*chunks: bytes) -> bytes:
    body = b"".join(chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def _vp8x(flags: int, width: int, height: int) -> bytes:
    size = (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return _riff_chunk(b"VP8X", bytes([flags, 0, 0, 0]) + size)


def _saved(im: Image.Image, fmt: str, **options: object) -> bytes:
    buffer = io.BytesIO()
    im.save(buffer, fmt, **options)
    return buffer.getvalue()


def _stored_or_refused(data: bytes) -> bytes:
    try:
        return bytes(make_storable(data, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return b""


def test_a_small_animated_webp_of_many_frames_is_bounded_in_time() -> None:
    frames = 30_000
    colours = [Image.new("RGBA", (1, 1), (i * 37 % 256, i * 91 % 256, i, 255)) for i in range(16)]
    pictures = [_saved(im, "WEBP", lossless=True)[12:] for im in colours]
    head = bytes(6) + bytes(6) + (10).to_bytes(3, "little") + b"\x00"
    data = _webp(
        _vp8x(0x1A, 1, 1),
        _riff_chunk(b"ANIM", bytes(6)),
        *(_riff_chunk(b"ANMF", head + pictures[i % 16]) for i in range(frames)),
        _riff_chunk(b"EXIF", fx.build_exif(orientation=6)),
    )
    assert len(data) < 1_600_000
    started = time.process_time()
    _stored_or_refused(data)
    assert time.process_time() - started < 8


@pytest.mark.parametrize("label", [b"VP8 ", b"VP8L", b"ALPH"])
def test_a_second_picture_chunk_of_a_still_webp_carries_no_exif(label: bytes) -> None:
    picture = _saved(fx.two_tone((40, 24)), "WEBP")[12:]
    stored = _stored_or_refused(_webp(_vp8x(0, 40, 24), picture, _riff_chunk(label, EXIF)))
    assert fx.SENTINEL not in stored


@pytest.mark.parametrize("magic", [b"IIRO", b"IIRS", b"IIU\x00"], ids=["orf", "orf-sp", "rw2"])
def test_a_raw_photo_built_on_tiff_is_refused(magic: bytes) -> None:
    """Olympus and Panasonic write a TIFF structure behind a magic of their
    own; the module says the raw formats built on TIFF are refused."""
    assert fx.SENTINEL not in _stored_or_refused(magic + fx.build_exif()[4:])


def test_a_photoshop_file_does_not_store_its_exif() -> None:
    tiff = fx.build_exif()
    tiff += b"\x00" * (len(tiff) % 2)
    resource = b"8BIM" + struct.pack(">HHI", 1058, 0, len(tiff)) + tiff
    data = (
        b"8BPS\x00\x01" + bytes(6) + struct.pack(">HIIHH", 3, 1, 1, 8, 3)
        + bytes(4) + struct.pack(">I", len(resource)) + resource
        + bytes(4) + b"\x00\x00" + b"\xff\x00\x00"
    )  # fmt: skip
    with Image.open(io.BytesIO(data)) as im:
        assert im.format == "PSD"
    assert fx.SENTINEL not in _stored_or_refused(data)


def test_the_default_image_of_a_rotated_apng_does_not_join_the_animation() -> None:
    still = fx.two_tone((40, 24))
    frames = [still.rotate(90 * i) for i in range(1, 4)]
    source = _saved(
        still, "PNG", save_all=True, append_images=frames, default_image=True,
        duration=[100, 200, 300], exif=fx.build_exif(orientation=6),
    )  # fmt: skip
    stored = bytes(make_storable(source, max_pixels=MAX_PIXELS))
    # acTL: the number of frames the animation plays.
    played = [struct.unpack(">I", d[d.index(b"acTL") + 4 :][:4])[0] for d in (source, stored)]
    assert played == [3, 3]
