"""Fifth adversarial check of task 18ed24d1, on 0f37c9e7.

Written by a verifier that did not write the change. Both tests failed on
0f37c9e7, and both are pictures that decoders already read one way and the
cleaned file makes them read another: a palette transparency longer than the
palette, which libpng ignores and the walk now cuts to fit, and a GIF that
says its loop count twice, whose last word the walk drops.
"""

from __future__ import annotations

import io
import struct
import zlib

from _apng_fixtures import MAX_PIXELS, chunk
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable


def _stored_or_refused(data: bytes) -> bytes:
    try:
        return bytes(make_storable(data, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return b""


def test_a_transparency_libpng_ignores_is_not_made_to_apply() -> None:
    """libpng (and ImageMagick, which says ``tRNS: invalid``) shows these
    pixels opaque, because the transparency is longer than the palette;
    Pillow shows them clear. Cut to fit, every reader shows them clear. The
    record says a picture decoders draw differently is refused."""
    header = struct.pack(">IIBBBBB", 16, 8, 8, 3, 0, 0, 0)
    rows = (b"\x00" + bytes(range(16))) * 8
    source = (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
        + chunk(b"PLTE", bytes(range(200)) * 3) + chunk(b"tRNS", bytes(256))
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    )  # fmt: skip
    stored = _stored_or_refused(source)
    assert not stored or b"tRNS" not in stored


def test_a_gif_keeps_the_loop_count_its_readers_apply() -> None:
    """Two NETSCAPE blocks, 0 then 3: Pillow plays it three times, the last
    count it reads; the stored file kept the first, so it plays forever."""
    frames = [Image.new("P", (20, 10), i) for i in (1, 2)]
    buffer = io.BytesIO()
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    data = buffer.getvalue()

    def loop(count: int) -> bytes:
        return b"\x21\xff\x0bNETSCAPE2.0\x03\x01" + struct.pack("<H", count) + b"\x00"

    at = data.index(b"\x21\xff\x0bNETSCAPE2.0")
    source = data[:at] + loop(0) + loop(3) + data[at + 19 :]
    with Image.open(io.BytesIO(source)) as im:
        assert im.info["loop"] == 3
    stored = _stored_or_refused(source)
    if stored:
        with Image.open(io.BytesIO(stored)) as im:
            assert im.info.get("loop") == 3
