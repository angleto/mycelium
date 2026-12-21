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
from PIL import Image

from mycelium_core.storable import ImageRefused, make_storable

MAX_PIXELS = 50_000_000
EXIF = b"Exif\x00\x00" + fx.build_exif(orientation=1)
WIDTH, HEIGHT = 8, 6


def _chunk(kind: bytes, payload: bytes) -> bytes:
    crc = struct.pack(">I", zlib.crc32(kind + payload))
    return struct.pack(">I", len(payload)) + kind + payload + crc


def _pixels(colour: tuple[int, ...], width: int = WIDTH, height: int = HEIGHT) -> bytes:
    return zlib.compress((b"\x00" + bytes(colour) * width) * height)


def _control(sequence: int, width: int = WIDTH, height: int = HEIGHT, ops: int = 0) -> bytes:
    """An ``fcTL`` at the corner, 100 ms; ``ops`` is disposal << 8 | blend."""
    fields = struct.pack(">IIIIIHHH", sequence, width, height, 0, 0, 10, 100, ops)
    return _chunk(b"fcTL", fields)


def _frame(sequence: int, data: bytes) -> bytes:
    return _chunk(b"fdAT", struct.pack(">I", sequence) + data)


def _count(frames: int) -> bytes:
    return _chunk(b"acTL", struct.pack(">II", frames, 0))


def _png(*chunks: bytes, orientation: int = 1, colour_type: int = 6) -> bytes:
    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, colour_type, 0, 0, 0)
    exif = _chunk(b"eXIf", fx.build_exif(orientation=orientation)) if orientation != 1 else b""
    body = _chunk(b"IHDR", header) + exif + b"".join(chunks) + _chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


RED, BLUE, GREEN, CLEAR = (255, 0, 0, 255), (0, 0, 255, 255), (0, 255, 0, 255), (0, 0, 0, 0)
STILL = _chunk(b"IDAT", _pixels(RED))


@pytest.mark.parametrize("declared", [0, 1, 2])
def test_a_rotated_png_whose_picture_is_only_a_frame_ends(declared: int) -> None:
    """In a process of its own with a CPU limit: the loop has no way out, and
    a thread that runs it cannot be stopped."""
    frames = _control(0) + _frame(1, _pixels(RED)) + _control(2) + _frame(3, _pixels(BLUE))
    data = _png(_count(declared), frames, orientation=6)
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


ANIMATED = _control(0) + STILL + _control(1) + _frame(2, _pixels(BLUE))
GRAY = _chunk(b"IDAT", zlib.compress((b"\x00" + bytes(WIDTH)) * HEIGHT))
UNDRAWN = {
    "a frame past the declared count": _png(_count(2), ANIMATED, _control(3), _frame(4, EXIF)),
    "a frame when the count comes after the picture": _png(
        STILL, _count(1), _control(0), _frame(1, EXIF)
    ),
    "a frame when the count is zero": _png(_count(0), STILL, _control(0), _frame(1, EXIF)),
    "a still picture after the frames": _png(_count(2), ANIMATED, _chunk(b"IDAT", EXIF)),
    "a palette of a grey picture": _png(
        _chunk(b"PLTE", EXIF.ljust(768, b"\x00")[:768]), GRAY, colour_type=0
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
            STILL, _control(0, ops=ops), _frame(1, _pixels(first)),
            _control(2, 2, 2, ops=1), _frame(3, _pixels(GREEN, 2, 2)),
        ]  # fmt: skip
    else:
        chunks = [
            _control(0, ops=ops), _chunk(b"IDAT", _pixels(first)),
            _control(1, 2, 2, ops=1), _frame(2, _pixels(GREEN, 2, 2)),
        ]  # fmt: skip
    stored = make_storable(_png(_count(2), *chunks, orientation=3), max_pixels=MAX_PIXELS)
    with Image.open(io.BytesIO(stored)) as im:
        im.seek(shown + bool(getattr(im, "default_image", False)))
        im.load()
        # Turned by half, the small green frame is at the far corner.
        assert im.convert("RGBA").getpixel((0, 0)) == CLEAR
