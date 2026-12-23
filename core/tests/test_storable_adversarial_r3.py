"""Third adversarial check of task 18ed24d1, on ee416063.

Written by a verifier that did not write the change. Each test here failed on
ee416063, except the control named as one: a PNG of 357 bytes that never ends,
whole chunks no decoder draws that are stored with what they carry, and the
default picture of an animated PNG showing through its rotated frames.
"""

from __future__ import annotations

import io
import resource
import struct
import subprocess
import sys
import zlib

import _image_fixtures as fx
import pytest
from _apng_fixtures import (
    BLUE,
    CLEAR,
    EXIF,
    GREEN,
    HEIGHT,
    MAX_PIXELS,
    RED,
    STILL,
    WIDTH,
    chunk,
    control,
    count,
    frame,
    pixels,
    png,
)
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable


@pytest.mark.parametrize("declared", [0, 1, 2])
def test_a_rotated_png_whose_picture_is_only_a_frame_ends(declared: int) -> None:
    """In a process of its own with a CPU limit: the loop has no way out, and
    a thread that runs it cannot be stopped."""
    frames = control(0) + frame(1, pixels(RED)) + control(2) + frame(3, pixels(BLUE))
    data = png(count(declared), frames, orientation=6)
    code = (
        "import sys\n"
        "from mycelium_core.storable import ImageRefused, make_storable\n"
        "try:\n"
        "    make_storable(sys.stdin.buffer.read(), max_pixels=50_000_000)\n"
        "except ImageRefused:\n"
        "    pass\n"
    )
    done = subprocess.run(  # noqa: S603  # this interpreter, a literal script
        [sys.executable, "-W", "ignore", "-c", code],
        input=data,
        capture_output=True,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CPU, (15, 15)),
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()[-300:]


ANIMATED = control(0) + STILL + control(1) + frame(2, pixels(BLUE))
GRAY = chunk(b"IDAT", zlib.compress((b"\x00" + bytes(WIDTH)) * HEIGHT))
UNDRAWN = {
    "a frame past the declared count": png(count(2), ANIMATED, control(3), frame(4, EXIF)),
    "a frame when the count comes after the picture": png(
        STILL, count(1), control(0), frame(1, EXIF)
    ),
    "a frame when the count is zero": png(count(0), STILL, control(0), frame(1, EXIF)),
    "a still picture after the frames": png(count(2), ANIMATED, chunk(b"IDAT", EXIF)),
    "a palette of a grey picture": png(
        chunk(b"PLTE", EXIF.ljust(768, b"\x00")[:768]), GRAY, colour_type=0
    ),
}


# Pillow warns that a count of zero is no animation and shows the still picture,
# which is what the case is about.
@pytest.mark.filterwarnings("ignore:Invalid APNG:UserWarning")
@pytest.mark.parametrize("name", UNDRAWN)
def test_a_png_chunk_no_decoder_draws_carries_no_exif(name: str) -> None:
    source = UNDRAWN[name]
    assert fx.SENTINEL in source
    with Image.open(io.BytesIO(source)) as im:  # an ordinary viewer opens it
        for index in range(getattr(im, "n_frames", 1)):
            im.seek(index)
            im.load()
    try:
        stored = bytes(make_storable(source, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return
    assert fx.SENTINEL not in stored


def test_a_webp_transparency_its_header_denies_carries_no_exif() -> None:
    buffer = io.BytesIO()
    fx.two_tone((40, 24)).save(buffer, "WEBP")
    plane = b"\x01" + EXIF  # says it is compressed, so its length is not checked
    header = bytes(4) + (39).to_bytes(3, "little") + (23).to_bytes(3, "little")
    body = b"".join(
        kind + struct.pack("<I", len(p)) + p + b"\x00" * (len(p) % 2)
        for kind, p in ((b"VP8X", header), (b"ALPH", plane))
    )
    body += buffer.getvalue()[12:]
    source = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
    with Image.open(io.BytesIO(source)) as im:
        im.load()
    try:
        stored = bytes(make_storable(source, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return
    assert fx.SENTINEL not in stored


@pytest.mark.parametrize("default", [False, True], ids=["control", "default-picture"])
@pytest.mark.parametrize(
    ("ops", "first", "shown"),
    [(0x0001, CLEAR, 0), (0x0200, BLUE, 1)],
    ids=["blend-over", "dispose-previous"],
)
def test_the_default_picture_does_not_show_through_the_frames(
    default: bool, ops: int, first: tuple[int, ...], shown: int
) -> None:
    """An animation starts on a transparent canvas, whatever the default
    picture is. The control is the same animation without one."""
    if default:
        chunks = [
            STILL, control(0, ops=ops), frame(1, pixels(first)),
            control(2, 2, 2, ops=1), frame(3, pixels(GREEN, 2, 2)),
        ]  # fmt: skip
    else:
        chunks = [
            control(0, ops=ops), chunk(b"IDAT", pixels(first)),
            control(1, 2, 2, ops=1), frame(2, pixels(GREEN, 2, 2)),
        ]  # fmt: skip
    stored = make_storable(png(count(2), *chunks, orientation=3), max_pixels=MAX_PIXELS)
    with Image.open(io.BytesIO(stored)) as im:
        im.seek(shown + bool(getattr(im, "default_image", False)))
        im.load()
        # Turned by half, the small green frame is at the far corner.
        assert im.convert("RGBA").getpixel((0, 0)) == CLEAR
