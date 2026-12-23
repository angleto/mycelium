"""Fourth adversarial check of task 18ed24d1, on d4709867.

Written by a verifier that did not write the change. Each test here failed on
d4709867: an EXIF block of 1 MB that takes gigabytes to look up one tag, whole
blocks of a GIF and a JPEG that no decoder draws, a WebP that loses the
transparency its viewers show, and a PNG palette longer than its depth needs.
"""

from __future__ import annotations

import io
import struct
import subprocess
import sys
import zlib

import _image_fixtures as fx
import pytest
from _apng_fixtures import EXIF, MAX_PIXELS, STILL, chunk, png
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable


def _saved(im: Image.Image, fmt: str, **options: object) -> bytes:
    buffer = io.BytesIO()
    im.save(buffer, fmt, **options)
    return buffer.getvalue()


def _stored_or_refused(data: bytes) -> bytes:
    try:
        return bytes(make_storable(data, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return b""


def test_an_exif_block_costs_its_own_size_to_read() -> None:
    """Every entry of the directory points at the same megabyte, and reading
    the orientation copied it once for each: 1,000 entries took 995 MB, 2,000
    took 1.9 GB, and a directory may have 65,535 of them over 10 MB."""
    entries, shared = 1_000, 1_000_000
    start = 8 + 2 + 12 * entries + 4
    directory = b"".join(
        struct.pack("<HHII", tag, 7, shared, start) for tag in range(1, entries + 1)
    )
    tiff = b"II*\x00" + struct.pack("<IH", 8, entries) + directory + bytes(4) + bytes(shared)
    code = (
        "import resource, sys\n"
        "from PIL import Image\n"
        "from mycelium_core.storable import ImageRefused, make_storable\n"
        "data = sys.stdin.buffer.read()\n"
        "before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "try:\n"
        "    make_storable(data, max_pixels=50_000_000)\n"
        "except ImageRefused:\n"
        "    pass\n"
        "print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before)\n"
    )
    done = subprocess.run(  # noqa: S603  # this interpreter, a literal script
        [sys.executable, "-c", code],
        input=png(chunk(b"eXIf", tiff), STILL),
        capture_output=True,
        check=True,
    )
    unit = 1 if sys.platform == "darwin" else 1024
    assert int(done.stdout) * unit < 100 * shared


def _sub_blocks(data: bytes) -> bytes:
    pieces = [data[i : i + 255] for i in range(0, len(data), 255)]
    return b"".join(bytes([len(p)]) + p for p in pieces) + b"\x00"


@pytest.mark.parametrize(
    "place",
    [(0, 0, 0, 0), (40, 24, 8, 8), (5000, 5000, 1, 1)],
    ids=["no-area", "beside-the-canvas", "far-from-it"],
)
def test_a_gif_frame_that_covers_no_canvas_carries_no_exif(
    place: tuple[int, int, int, int],
) -> None:
    clean = _saved(fx.two_tone((40, 24)).convert("P"), "GIF")
    frame = b"\x2c" + struct.pack("<HHHH", *place) + b"\x00\x08" + _sub_blocks(EXIF)
    assert fx.SENTINEL not in _stored_or_refused(clean[:-1] + frame + b"\x3b")


def test_a_scan_after_a_whole_baseline_picture_carries_no_exif() -> None:
    """A baseline picture is complete when each component has had its scan;
    libjpeg warns that it did not expect another and draws nothing of it."""
    clean = _saved(fx.two_tone((40, 24)), "JPEG")
    at = clean.index(b"\xff\xda")
    header = clean[at : at + 2 + struct.unpack(">H", clean[at + 2 : at + 4])[0]]
    extra = header + EXIF.replace(b"\xff", b"")
    assert fx.SENTINEL not in _stored_or_refused(clean[:-2] + extra + clean[-2:])


def test_a_webp_does_not_lose_the_transparency_its_viewers_show() -> None:
    """libwebp's own decoder (dwebp 1.5) and ImageMagick draw the plane of a
    still picture whether or not the header declares it: without the plane
    the picture shows what was transparent. Refused, as in an animation, or
    kept; not changed in silence."""
    data = bytearray(_saved(Image.new("RGBA", (40, 24), (255, 0, 0, 0)), "WEBP", quality=80))
    assert data[12:16] == b"VP8X"
    assert b"ALPH" in data
    data[20] &= ~0x10
    stored = _stored_or_refused(bytes(data))
    assert not stored or b"ALPH" in stored


def test_a_palette_longer_than_its_depth_needs_is_no_reason_to_refuse() -> None:
    """libpng, and so every viewer built on it, ignores the entries past the
    depth; stored whole on ee416063."""
    palette = chunk(b"PLTE", bytes(range(256)) * 3)
    row = b"\x00" + bytes(8 // 2)
    head = struct.pack(">IIBBBBB", 8, 6, 4, 3, 0, 0, 0)
    source = (
        png()[:8] + chunk(b"IHDR", head) + palette
        + chunk(b"IDAT", zlib.compress(row * 6)) + chunk(b"IEND", b"")
    )  # fmt: skip
    with Image.open(io.BytesIO(source)) as im:
        shown = im.convert("RGB").tobytes()
    stored = make_storable(source, max_pixels=MAX_PIXELS)
    with Image.open(io.BytesIO(stored)) as im:
        assert im.convert("RGB").tobytes() == shown
