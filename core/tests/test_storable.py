"""An image reaches storage without its metadata (``mycelium_core.storable``).

The fixtures (``_image_fixtures``) put a ``SENTINEL`` string in every metadata
location and write the EXIF block by hand. Each output is checked three ways
that do not share a parser with the code under test: a substring search for
the sentinel, ``exifread`` (which shares no code with Pillow), and the
container walk of the format done here by hand where it matters.

``exifread`` 3.5.1 cannot see the EXIF of these WebP files (it skips RIFF
chunks without their padding byte), so for WebP the control that EXIF was
there to begin with is Pillow's, and the absence afterwards is the sentinel
search plus the chunk list.

Observed failing against the tree before this module (8d8d3452): the service
stored the uploaded bytes as they came, so every sentinel and the GPS IFD were
in the stored bytes (``test_api_upload_drops_gps`` in the api suite records
the same against the REST route).
"""

from __future__ import annotations

import io
import pickle
import struct
from collections.abc import AsyncIterator

import _image_fixtures as fx
import exifread
import pytest
from PIL import Image, ImageOps

from mycelium_core import storable
from mycelium_core.storable import (
    ImageFormat,
    ImageRefused,
    NotStorable,
    RefusalReason,
    StorableBinary,
    StorableBytes,
    detect,
    ensure_storable,
    make_storable,
    storable_stream,
)

BIG = 50_000_000


def _exif_tags(data: bytes) -> dict[str, object]:
    return dict(exifread.process_file(io.BytesIO(data), details=True))


def _gps_tags(data: bytes) -> list[str]:
    return [k for k in _exif_tags(data) if k.startswith("GPS")]


def _png_chunks(data: bytes) -> list[bytes]:
    pos, kinds = 8, []
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kinds.append(data[pos + 4 : pos + 8])
        pos += 12 + length
    return kinds


def _webp_chunks(data: bytes) -> list[bytes]:
    pos, kinds = 12, []
    while pos < len(data):
        (size,) = struct.unpack("<I", data[pos + 4 : pos + 8])
        kinds.append(data[pos : pos + 4])
        pos += 8 + size + size % 2
    return kinds


def _jpeg_markers(data: bytes) -> list[int]:
    """Markers before the first scan, walked by hand."""
    pos, markers = 2, []
    while data[pos + 1] != 0xDA:
        markers.append(data[pos + 1])
        (length,) = struct.unpack(">H", data[pos + 2 : pos + 4])
        pos += 2 + length
    return markers


def _clean_everywhere(data: bytes) -> None:
    assert fx.SENTINEL not in data
    assert b"Exif\x00\x00" not in data
    assert b"GPSLatitude" not in data
    assert _exif_tags(data) == {}
    with Image.open(io.BytesIO(data)) as im:
        assert dict(im.getexif()) == {}
        assert "exif" not in im.info and "xmp" not in im.info and "comment" not in im.info


# --- JPEG ------------------------------------------------------------------


def test_jpeg_fixture_carries_what_the_test_says_it_does() -> None:
    """The positive control: the reader that must find nothing afterwards
    finds the GPS, the thumbnail and the orientation before."""
    raw = fx.jpeg_with_everything()
    tags = _exif_tags(raw)
    assert {"GPS GPSLatitude", "GPS GPSLongitude"} <= set(tags)
    assert "JPEGThumbnail" in tags
    assert str(tags["Image Orientation"]).startswith("Rotated 90")
    assert raw.count(fx.SENTINEL) >= 8


def test_jpeg_loses_exif_gps_thumbnail_xmp_iptc_comment_and_trailer() -> None:
    out = make_storable(fx.jpeg_with_everything(orientation=1), max_pixels=BIG)
    _clean_everywhere(out)
    assert out.image_mime == "image/jpeg"
    # JFIF, ICC, tables, frame: nothing else before the scan.
    assert set(_jpeg_markers(out)) <= {0xE0, 0xE2, 0xDB, 0xC4, 0xC0, 0xDD}
    assert out.endswith(b"\xff\xd9")


def test_a_jfif_thumbnail_goes_with_its_segment() -> None:
    raw = fx.jpeg_with_jfif_thumbnail()
    assert fx.SENTINEL in raw
    out = make_storable(raw, max_pixels=BIG)
    assert fx.SENTINEL not in out
    assert 0xE0 not in _jpeg_markers(out)
    with Image.open(io.BytesIO(raw)) as a, Image.open(io.BytesIO(out)) as b:
        assert a.tobytes() == b.tobytes()


def test_jpeg_without_rotation_keeps_its_pixels_bit_for_bit() -> None:
    raw = fx.jpeg_with_everything(orientation=1)
    out = make_storable(raw, max_pixels=BIG)
    with Image.open(io.BytesIO(raw)) as a, Image.open(io.BytesIO(out)) as b:
        assert a.tobytes() == b.tobytes()


def test_jpeg_keeps_its_icc_profile() -> None:
    out = make_storable(fx.jpeg_with_everything(orientation=6), max_pixels=BIG)
    with Image.open(io.BytesIO(out)) as im:
        assert im.info["icc_profile"] == fx.srgb_icc()


def _quadrants() -> Image.Image:
    im = Image.new("RGB", (40, 20), (230, 20, 20))
    im.paste((20, 230, 20), (20, 0, 40, 10))
    im.paste((20, 20, 230), (0, 10, 20, 20))
    im.paste((240, 240, 240), (20, 10, 40, 20))
    return im


def _corners(im: Image.Image) -> list[tuple[int, ...]]:
    w, h = im.size
    rgb = im.convert("RGB")
    return [rgb.getpixel((x, y)) for x, y in ((2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3))]  # type: ignore[misc]


def _near(a: list[tuple[int, ...]], b: list[tuple[int, ...]]) -> bool:
    pairs = zip(a, b, strict=True)
    return all(abs(p - q) < 40 for x, y in pairs for p, q in zip(x, y, strict=True))


@pytest.mark.parametrize("orientation", [2, 3, 4, 5, 6, 7, 8])
def test_every_orientation_is_applied_to_the_pixels(orientation: int) -> None:
    """Oracle: Pillow's ``exif_transpose`` on the original, which shares no
    table with ``storable._transpose_method``."""
    buffer = io.BytesIO()
    _quadrants().save(buffer, "JPEG", quality=95)
    exif = b"Exif\x00\x00" + fx.build_exif(orientation=orientation)
    raw = buffer.getvalue()[:2] + fx._segment(0xE1, exif) + buffer.getvalue()[2:]
    out = make_storable(raw, max_pixels=BIG)
    with Image.open(io.BytesIO(raw)) as original, Image.open(io.BytesIO(out)) as stored:
        expected = ImageOps.exif_transpose(original)
        assert stored.size == expected.size
        assert _near(_corners(stored), _corners(expected))
    _clean_everywhere(out)


def test_rotated_jpeg_is_reencoded_with_its_own_quantisation() -> None:
    raw = fx.jpeg_with_everything(orientation=6, size=(64, 32))
    out = make_storable(raw, max_pixels=BIG)
    with Image.open(io.BytesIO(raw)) as a, Image.open(io.BytesIO(out)) as b:
        assert b.quantization == a.quantization  # type: ignore[attr-defined]


# --- PNG -------------------------------------------------------------------


def test_png_loses_text_itxt_xmp_exif_private_chunks_and_trailer() -> None:
    raw = fx.png_with_everything()
    assert _gps_tags(raw)
    assert {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"prVt"} <= set(_png_chunks(raw))
    out = make_storable(raw, max_pixels=BIG)
    _clean_everywhere(out)
    assert set(_png_chunks(out)) == {b"IHDR", b"iCCP", b"IDAT", b"IEND"}
    with Image.open(io.BytesIO(raw)) as a, Image.open(io.BytesIO(out)) as b:
        assert a.tobytes() == b.tobytes()
        assert b.info["icc_profile"] == fx.srgb_icc()


def test_png_with_orientation_is_rotated() -> None:
    out = make_storable(fx.png_with_everything(orientation=6), max_pixels=BIG)
    _clean_everywhere(out)
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (20, 40)
        assert im.convert("RGB").getpixel((10, 5)) == (220, 20, 20)
        assert im.convert("RGB").getpixel((10, 35)) == (20, 20, 220)


def test_animated_png_keeps_its_frames_with_and_without_rotation() -> None:
    for orientation, size in ((1, (40, 20)), (6, (20, 40))):
        raw = fx.png_with_everything(orientation=orientation, frames=3)
        out = make_storable(raw, max_pixels=BIG)
        _clean_everywhere(out)
        assert b"acTL" in _png_chunks(out)
        with Image.open(io.BytesIO(out)) as im:
            assert (im.size, im.n_frames) == (size, 3)  # type: ignore[attr-defined]


# --- WebP ------------------------------------------------------------------


def test_webp_loses_exif_and_xmp_and_its_flags() -> None:
    raw = fx.webp_with_everything()
    with Image.open(io.BytesIO(raw)) as im:
        assert im.getexif().get_ifd(0x8825), "positive control: the GPS IFD is there"
    out = make_storable(raw, max_pixels=BIG)
    _clean_everywhere(out)
    assert set(_webp_chunks(out)) <= {b"VP8X", b"ICCP", b"VP8 ", b"VP8L", b"ALPH"}
    assert out[20] & 0x0C == 0  # VP8X: neither the EXIF nor the XMP flag
    with Image.open(io.BytesIO(out)) as im:
        assert im.info["icc_profile"] == fx.srgb_icc()


def test_animated_webp_keeps_its_frames() -> None:
    out = make_storable(fx.webp_with_everything(frames=3), max_pixels=BIG)
    _clean_everywhere(out)
    with Image.open(io.BytesIO(out)) as im:
        assert im.n_frames == 3  # type: ignore[attr-defined]


def test_rotated_lossless_webp_stays_lossless_and_animated() -> None:
    out = make_storable(
        fx.webp_with_everything(orientation=8, frames=2, lossless=True), max_pixels=BIG
    )
    _clean_everywhere(out)
    assert b"VP8L" in out
    with Image.open(io.BytesIO(out)) as im:
        assert (im.size, im.n_frames) == ((20, 40), 2)  # type: ignore[attr-defined]


# --- GIF -------------------------------------------------------------------


def test_animated_gif_loses_comment_and_xmp_and_keeps_frames_and_loop() -> None:
    raw = fx.gif_with_everything(frames=3)
    out = make_storable(raw, max_pixels=BIG)
    assert fx.SENTINEL in raw and fx.SENTINEL not in out
    with Image.open(io.BytesIO(out)) as im:
        assert im.n_frames == 3  # type: ignore[attr-defined]
        assert im.info.get("loop") == 0
        assert "comment" not in im.info


# --- what is refused, what passes ------------------------------------------


@pytest.mark.parametrize(
    ("head", "name"),
    [
        (b"II*\x00\x08\x00\x00\x00", "TIFF"),
        (b"MM\x00*\x00\x00\x00\x08", "TIFF"),
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic", "HEIC/HEIF"),
        (b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1heic", "HEIC/HEIF"),
        (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00avifmif1miaf", "AVIF"),
        (b"\x00\x00\x00\x0cJXL \r\n\x87\n", "JPEG XL"),
        (b"\xff\x0a\xfa\x7f", "JPEG XL"),
        (b"\x00\x00\x00\x0cjP  \r\n\x87\n", "JPEG 2000"),
    ],
)
def test_formats_that_cannot_be_cleaned_are_refused(head: bytes, name: str) -> None:
    with pytest.raises(ImageRefused) as caught:
        make_storable(head + b"\x00" * 64, max_pixels=BIG)
    assert caught.value.reason is RefusalReason.UNSUPPORTED_FORMAT
    assert caught.value.format_name == name


@pytest.mark.parametrize(
    "data",
    [
        b"plain text, a note about GPS\n",
        b"%PDF-1.4\n%\xe2\xe3\n",
        b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2",  # an MP4 video
        b"BM" + b"\x00" * 60,  # BMP: no metadata container
        b"",
    ],
)
def test_what_is_not_a_cleanable_image_is_stored_byte_for_byte(data: bytes) -> None:
    out = make_storable(data, max_pixels=BIG)
    assert out == data and out.image_mime is None


@pytest.mark.parametrize(
    "data",
    [
        fx.jpeg_with_everything(orientation=1)[:400],  # cut inside the EXIF block
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 40,  # no frame, no scan
        b"GIF89a, then a text file that starts like one",
        b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x00IEND\xae\x42\x60\x82",  # no IHDR
        b"RIFF\xff\xff\x00\x00WEBPVP8 ",  # RIFF longer than the file
    ],
)
def test_an_image_that_cannot_be_read_is_refused_not_stored_opaque(data: bytes) -> None:
    with pytest.raises(ImageRefused) as caught:
        make_storable(data, max_pixels=BIG)
    assert caught.value.reason is RefusalReason.UNREADABLE


def test_an_unknown_critical_png_chunk_is_unreadable() -> None:
    raw = fx.png_canvas(2, 2)
    at = raw.index(b"IEND") - 4
    alien = b"\x00\x00\x00\x00ZZZZ\x00\x00\x00\x00"
    with pytest.raises(ImageRefused) as caught:
        make_storable(raw[:at] + alien + raw[at:], max_pixels=BIG)
    assert caught.value.reason is RefusalReason.UNREADABLE


def test_a_name_or_a_declared_type_does_not_decide() -> None:
    """There is no name in the signature: the content decides alone."""
    assert detect(fx.jpeg_with_everything()[:64]) is ImageFormat.JPEG


# --- limits ----------------------------------------------------------------


def test_a_canvas_over_the_pixel_limit_is_refused_before_any_decode() -> None:
    bomb = fx.png_canvas(60_000, 60_000)  # 3.6 billion pixels in 70 bytes
    with pytest.raises(ImageRefused) as caught:
        make_storable(bomb, max_pixels=BIG)
    assert caught.value.reason is RefusalReason.TOO_MANY_PIXELS


def test_the_pixel_limit_is_inclusive() -> None:
    assert make_storable(fx.png_canvas(100, 100), max_pixels=10_000)
    with pytest.raises(ImageRefused):
        make_storable(fx.png_canvas(100, 100), max_pixels=9_999)


def test_a_rotated_animation_is_charged_for_every_frame() -> None:
    raw = fx.png_with_everything(orientation=6, frames=3)  # 3 x 800 pixels
    assert make_storable(raw, max_pixels=2_400)
    with pytest.raises(ImageRefused) as caught:
        make_storable(raw, max_pixels=2_399)
    assert caught.value.reason is RefusalReason.TOO_MANY_PIXELS


# --- the type --------------------------------------------------------------


def test_storable_bytes_are_minted_only_here() -> None:
    with pytest.raises(NotStorable):
        StorableBytes(b"x", None, object())
    out = make_storable(b"abc", max_pixels=BIG)
    assert type(out[:2]) is bytes and type(out + b"d") is bytes
    assert type(pickle.loads(pickle.dumps(out))) is bytes  # noqa: S301 (our own bytes)
    assert ensure_storable(out) is out
    with pytest.raises(NotStorable):
        ensure_storable(b"abc")
    with pytest.raises(NotStorable):
        ensure_storable(bytearray(b"abc"))


def test_the_column_type_refuses_plain_bytes() -> None:
    column = StorableBinary()
    assert column.process_bind_param(None, None) is None  # type: ignore[arg-type]
    assert column.process_bind_param(make_storable(b"x", max_pixels=BIG), None) == b"x"  # type: ignore[arg-type]
    with pytest.raises(NotStorable):
        column.process_bind_param(b"x", None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "build",
    [
        fx.jpeg_with_everything,
        lambda: fx.jpeg_with_everything(orientation=1),
        fx.png_with_everything,
        lambda: fx.png_with_everything(orientation=6, frames=2),
        fx.webp_with_everything,
        lambda: fx.webp_with_everything(orientation=6),
        fx.gif_with_everything,
    ],
)
def test_cleaning_is_idempotent(build: object) -> None:
    """A clean file comes back byte for byte, so a second upload of the same
    picture stores the same bytes and size as the first."""
    once = make_storable(build(), max_pixels=BIG)  # type: ignore[operator]
    assert make_storable(once, max_pixels=BIG) == once
    assert make_storable(build(), max_pixels=BIG) == once  # type: ignore[operator]


def test_an_encoder_that_writes_metadata_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    real = storable._rotate

    def leaky(*args: object, **kwargs: object) -> bytes:
        out = real(*args, **kwargs)  # type: ignore[arg-type]
        return out[:2] + fx._segment(0xFE, b"leak") + out[2:]

    monkeypatch.setattr(storable, "_rotate", leaky)
    with pytest.raises(RuntimeError):
        make_storable(fx.jpeg_with_everything(orientation=6), max_pixels=BIG)


# --- streams ---------------------------------------------------------------


async def _chunks(data: bytes, size: int) -> AsyncIterator[bytes]:
    for i in range(0, len(data), size):
        yield data[i : i + size]


async def _collect(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([c async for c in stream])


async def test_a_streamed_image_is_cleaned() -> None:
    raw = fx.jpeg_with_everything()
    stream = await storable_stream(_chunks(raw, 100), max_image_bytes=1 << 20, max_pixels=BIG)
    out = await _collect(stream)
    assert stream.image_mime == "image/jpeg"
    assert out == make_storable(raw, max_pixels=BIG)
    assert stream.head == out[:64]


async def test_a_stream_that_is_not_an_image_passes_chunk_by_chunk() -> None:
    pulled: list[int] = []

    async def source() -> AsyncIterator[bytes]:
        for i in range(10):
            pulled.append(i)
            yield bytes([65 + i]) * 1000

    stream = await storable_stream(source(), max_image_bytes=10, max_pixels=BIG, head_bytes=1)
    assert pulled == [0], "only the head is read before the store starts"
    assert stream.image_mime is None and stream.head == b"A" * 1000
    assert await _collect(stream) == b"".join(bytes([65 + i]) * 1000 for i in range(10))


async def test_a_streamed_image_past_the_byte_ceiling_is_refused() -> None:
    raw = fx.jpeg_with_everything()
    assert await storable_stream(_chunks(raw, 64), max_image_bytes=len(raw), max_pixels=BIG)
    with pytest.raises(ImageRefused) as caught:
        await storable_stream(_chunks(raw, 64), max_image_bytes=len(raw) - 1, max_pixels=BIG)
    assert caught.value.reason is RefusalReason.TOO_LARGE


async def test_scrub_runs_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    names: list[str] = []
    real = storable.make_storable

    def spy(data: bytes, *, max_pixels: int) -> StorableBytes:
        names.append(threading.current_thread().name)
        return real(data, max_pixels=max_pixels)

    monkeypatch.setattr(storable, "make_storable", spy)
    out = await storable.scrub(fx.jpeg_with_everything(), max_pixels=BIG)
    assert out.image_mime == "image/jpeg"
    assert names and names[0].startswith("image-scrub")
