"""Images that carry every kind of metadata ``mycelium_core.storable`` must drop.

Repo-root module, like ``_fake_attachment_store``, so core and api tests share
it. Every metadata location holds a ``SENTINEL`` string, so a test can check
the stored bytes with a plain substring search, which depends on no parser at
all, as well as with an EXIF reader that shares no code with Pillow
(``exifread``). The EXIF block is written by hand here, not by Pillow, so the
fixture does not depend on the library under test to place its GPS.

Built at test time rather than committed: the repository stays free of
binary fixtures whose content nobody can review, and each builder says what
it put where.
"""

from __future__ import annotations

import functools
import io
import struct
from typing import Any

from PIL import Image, ImageCms, PngImagePlugin

SENTINEL = b"SENTINEL"

# Turin, as the GPS IFD stores it: degrees, minutes, seconds as rationals.
GPS_LAT = ((45, 1), (4, 1), (1234, 100))
GPS_LON = ((7, 1), (41, 1), (5678, 100))

_ASCII, _SHORT, _LONG, _RATIONAL, _UNDEFINED = 2, 3, 4, 5, 7


def _entry_size(raw: bytes) -> int:
    return 12 + (len(raw) + len(raw) % 2 if len(raw) > 4 else 0)


def _ifd_size(entries: list[tuple[int, int, int, bytes]]) -> int:
    return 2 + 4 + sum(_entry_size(raw) for *_, raw in entries)


def _ifd(entries: list[tuple[int, int, int, bytes]], offset: int, next_ifd: int) -> bytes:
    entries = sorted(entries)
    data_at = offset + 2 + 12 * len(entries) + 4
    head = struct.pack("<H", len(entries))
    tail = b""
    for tag, kind, count, raw in entries:
        if len(raw) <= 4:
            head += struct.pack("<HHI", tag, kind, count) + raw.ljust(4, b"\x00")
        else:
            head += struct.pack("<HHII", tag, kind, count, data_at + len(tail))
            tail += raw + (b"\x00" if len(raw) % 2 else b"")
    return head + struct.pack("<I", next_ifd) + tail


def _rationals(values: tuple[tuple[int, int], ...]) -> bytes:
    return b"".join(struct.pack("<II", n, d) for n, d in values)


def build_exif(*, orientation: int = 1, thumbnail: bytes | None = None, tag: str = "") -> bytes:
    """A little-endian TIFF EXIF structure: IFD0 (Make, Orientation), the
    Exif IFD (a MakerNote), the GPS IFD (latitude and longitude) and, with
    ``thumbnail``, IFD1 pointing at an embedded JPEG thumbnail."""
    make = SENTINEL + f"-MAKE{tag}".encode() + b"\x00"
    makernote = SENTINEL + f"-MAKERNOTE{tag}".encode()
    gps = [
        (0x0001, _ASCII, 2, b"N\x00"),
        (0x0002, _RATIONAL, 3, _rationals(GPS_LAT)),
        (0x0003, _ASCII, 2, b"E\x00"),
        (0x0004, _RATIONAL, 3, _rationals(GPS_LON)),
    ]
    exif_ifd = [(0x927C, _UNDEFINED, len(makernote), makernote)]
    pointer = struct.pack("<I", 0)
    ifd0 = [
        (0x010F, _ASCII, len(make), make),
        (0x0112, _SHORT, 1, struct.pack("<H", orientation)),
        (0x8769, _LONG, 1, pointer),
        (0x8825, _LONG, 1, pointer),
    ]
    ifd1 = [(0x0201, _LONG, 1, pointer), (0x0202, _LONG, 1, pointer)] if thumbnail else []
    at_ifd0 = 8
    at_exif = at_ifd0 + _ifd_size(ifd0)
    at_gps = at_exif + _ifd_size(exif_ifd)
    at_ifd1 = at_gps + _ifd_size(gps)
    at_thumb = at_ifd1 + (_ifd_size(ifd1) if thumbnail else 0)
    ifd0 = [
        (t, k, c, struct.pack("<I", at_exif if t == 0x8769 else at_gps))
        if t in (0x8769, 0x8825)
        else (t, k, c, r)
        for t, k, c, r in ifd0
    ]
    out = b"II*\x00" + struct.pack("<I", at_ifd0)
    out += _ifd(ifd0, at_ifd0, at_ifd1 if thumbnail else 0)
    out += _ifd(exif_ifd, at_exif, 0)
    out += _ifd(gps, at_gps, 0)
    if thumbnail:
        ifd1 = [
            (0x0201, _LONG, 1, struct.pack("<I", at_thumb)),
            (0x0202, _LONG, 1, struct.pack("<I", len(thumbnail))),
        ]
        out += _ifd(ifd1, at_ifd1, 0)
        out += thumbnail
    return out


def _segment(marker: int, payload: bytes) -> bytes:
    if len(payload) + 2 > 0xFFFF:
        raise ValueError("a JPEG segment holds at most 65533 bytes")
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def two_tone(size: tuple[int, int] = (40, 20)) -> Image.Image:
    """Left half red, right half blue: a rotation moves the colours somewhere
    a test can name."""
    im = Image.new("RGB", size, (220, 20, 20))
    im.paste((20, 20, 220), (size[0] // 2, 0, size[0], size[1]))
    return im


@functools.cache
def srgb_icc() -> bytes:
    """One sRGB profile per run: littlecms stamps a profile with the time it
    was created, so two calls a second apart differ, and a test comparing a
    stored profile with a fresh one would flake on the boundary."""
    profile: Any = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    data: bytes = profile.tobytes()
    return data


def _plain_jpeg(im: Image.Image, **options: Any) -> bytes:
    buffer = io.BytesIO()
    im.save(buffer, "JPEG", quality=95, **options)
    return buffer.getvalue()


def _with_segments(jpeg: bytes, segments: list[bytes]) -> bytes:
    if jpeg[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    return jpeg[:2] + b"".join(segments) + jpeg[2:]


def thumbnail_with_gps() -> bytes:
    """The embedded thumbnail: a JPEG with its own EXIF, GPS included."""
    small = _plain_jpeg(two_tone((8, 4)))
    return _with_segments(small, [_segment(0xE1, b"Exif\x00\x00" + build_exif(tag="-THUMB"))])


def jpeg_with_everything(*, orientation: int = 6, size: tuple[int, int] = (40, 20)) -> bytes:
    """A JPEG with EXIF (GPS, MakerNote, orientation, a thumbnail that has GPS
    of its own), XMP, IPTC in a Photoshop block, a comment, an MPF-style
    second image after the end marker, and an sRGB ICC profile."""
    exif = b"Exif\x00\x00" + build_exif(orientation=orientation, thumbnail=thumbnail_with_gps())
    xmp = (
        b"http://ns.adobe.com/xap/1.0/\x00"
        b"<x:xmpmeta xmlns:x='adobe:ns:meta/'><exif:GPSLatitude>45,4.2N</exif:GPSLatitude>"
        + SENTINEL
        + b"-XMP</x:xmpmeta>"
    )
    iptc = b"Photoshop 3.0\x008BIM\x04\x04\x00\x00\x00\x00\x00\x10\x1c\x02\x78\x00\x0c" + (
        SENTINEL + b"-IPTC"
    )
    base = _plain_jpeg(two_tone(size), icc_profile=srgb_icc())
    body = _with_segments(
        base,
        [
            _segment(0xE1, exif),
            _segment(0xE1, xmp),
            _segment(0xED, iptc),
            _segment(0xFE, SENTINEL + b"-COMMENT"),
            _segment(0xEB, SENTINEL + b"-APP11"),
            # APP2 is shared: the ICC profile stays, FlashPix (camera data) goes.
            _segment(0xE2, b"FPXR\x00" + SENTINEL + b"-FPXR"),
        ],
    )
    trailer = _with_segments(
        _plain_jpeg(two_tone((8, 8))),
        [_segment(0xE1, b"Exif\x00\x00" + build_exif(tag="-TRAILER"))],
    )
    return body + trailer


def png_with_everything(*, orientation: int = 1, frames: int = 1) -> bytes:
    """A PNG (an APNG with ``frames`` > 1) with tEXt, zTXt, iTXt XMP, eXIf
    (GPS, orientation), a private chunk, an ICC profile and bytes after IEND."""
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", (SENTINEL + b"-TEXT").decode())
    info.add_text("Author", (SENTINEL + b"-ZTXT").decode(), zip=True)
    info.add_itxt(
        "XML:com.adobe.xmp",
        "<x:xmpmeta><exif:GPSLatitude>45,4.2N</exif:GPSLatitude>SENTINEL-PNG-XMP</x:xmpmeta>",
    )
    info.add(b"prVt", SENTINEL + b"-PRIVATE")
    images = [two_tone() for _ in range(frames)]
    for index, im in enumerate(images):
        im.putpixel((0, 0), (index * 40 % 256, 0, 0))
    buffer = io.BytesIO()
    options: dict[str, Any] = {
        "pnginfo": info,
        "exif": build_exif(orientation=orientation),
        "icc_profile": srgb_icc(),
    }
    if frames > 1:
        options.update(save_all=True, append_images=images[1:], duration=100, loop=0)
    images[0].save(buffer, "PNG", **options)
    return buffer.getvalue() + SENTINEL + b"-AFTER-IEND"


def webp_with_everything(*, orientation: int = 1, frames: int = 1, lossless: bool = False) -> bytes:
    """A WebP with an EXIF chunk (GPS, orientation), XMP and an ICC profile.

    The EXIF chunk is appended by hand with the ``Exif\\0\\0`` prefix some
    writers use, which is also the only form ``exifread`` finds; Pillow
    writes it without the prefix, and the walk reads both."""
    images = [two_tone() for _ in range(frames)]
    for index, im in enumerate(images):
        im.putpixel((0, 0), (index * 40 % 256, 0, 0))
    buffer = io.BytesIO()
    options: dict[str, Any] = {
        "xmp": SENTINEL + b"-WEBP-XMP",
        "icc_profile": srgb_icc(),
        "lossless": lossless,
    }
    if frames > 1:
        options.update(save_all=True, append_images=images[1:], duration=100, loop=0)
    images[0].save(buffer, "WEBP", **options)
    data = buffer.getvalue()
    if data[12:16] != b"VP8X":
        raise ValueError("Pillow wrote a simple WebP: the ICC profile should force VP8X")
    exif = b"Exif\x00\x00" + build_exif(orientation=orientation)
    chunk = b"EXIF" + struct.pack("<I", len(exif)) + exif + (b"\x00" if len(exif) % 2 else b"")
    body = data[12:20] + bytes([data[20] | 0x08]) + data[21:] + chunk
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def gif_with_everything(*, frames: int = 3) -> bytes:
    """An animated GIF with a comment extension and an XMP application
    extension (inserted by hand, Pillow does not write one)."""
    images = []
    for index in range(frames):
        im = two_tone()
        im.paste((20, 200, 20), (index * 4, 0, index * 4 + 4, 4))
        images.append(im.convert("P"))
    buffer = io.BytesIO()
    images[0].save(
        buffer,
        "GIF",
        save_all=frames > 1,
        append_images=images[1:],
        duration=80,
        loop=0,
        comment=SENTINEL + b"-GIF-COMMENT",
    )
    data = buffer.getvalue()
    payload = SENTINEL + b"-GIF-XMP"
    xmp = b"\x21\xff\x0bXMP DataXMP" + bytes([len(payload)]) + payload + b"\x00"
    trailer = data.rindex(b"\x3b")
    return data[:trailer] + xmp + data[trailer:]


def png_canvas(width: int, height: int) -> bytes:
    """A PNG whose header declares ``width`` x ``height`` with almost no
    pixel data: what a decompression bomb looks like to a header reader."""
    import zlib

    def chunk(kind: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\x00"))
        + chunk(b"IEND", b"")
    )


def jpeg_with_jfif_thumbnail() -> bytes:
    """A JPEG whose JFIF segment carries an 8x1 thumbnail (uncompressed RGB,
    24 bytes, here the sentinel's) in place of Pillow's thumbnail-free one."""
    base = _plain_jpeg(two_tone())
    if base[2:4] != b"\xff\xe0":
        raise ValueError("Pillow wrote no JFIF segment first")
    (length,) = struct.unpack(">H", base[4:6])
    thumbnail = (SENTINEL + b"-JFIF-THUMBNAIL!")[:24]
    jfif = b"JFIF\x00\x01\x02\x00\x00\x01\x00\x01" + bytes([8, 1]) + thumbnail
    return base[:2] + _segment(0xE0, jfif) + base[4 + length :]
