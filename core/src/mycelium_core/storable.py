"""Bytes that may be written to storage: an image arrives there without its metadata.

A photo carries EXIF, and EXIF carries where it was taken. Stored as uploaded,
that position reaches every member of the workspace and every download. This
module is the one way to obtain the type the stores accept:

- ``StorableBytes`` is a ``bytes`` that only :func:`make_storable` mints. The
  attachment stores (``attachment_store``) take it in ``put``, and the columns
  that hold image bytes in a row (``attachments.data``, ``users.avatar_data``,
  ``issuer_profiles.logo_data``) are a ``StorableBinary`` that refuses anything
  else at flush time. Every ``bytes`` operation (slicing, concatenation) returns
  plain ``bytes``, so the type cannot be laundered by editing it.
- ``StorableStream`` is the streaming counterpart for ``stream_put``.

What happens to the bytes depends on what they are, read from their first bytes
and never from the name or the declared type, so a JPEG called ``notes.txt`` is
cleaned like any other JPEG:

- JPEG, PNG (APNG included), WebP (animated included) and GIF are rewritten at
  the container level: the segments, chunks or blocks that carry pixels and
  colour are copied verbatim, everything else is dropped. That drops EXIF (and
  with it GPS, the MakerNote and the embedded thumbnail, which live inside the
  EXIF block), XMP, IPTC and Photoshop blocks, comments, PNG text chunks
  (``tEXt``, ``zTXt``, ``iTXt``) and ``eXIf``, WebP ``EXIF``/``XMP``, GIF
  comment and application extensions, JPEG MPF secondary images and anything
  after the end-of-image marker. Nothing is decoded, so the pixels are
  untouched and a file that is already clean comes back byte for byte: the
  operation is idempotent, which keeps a re-upload's bytes and size stable.
- When EXIF says the picture is rotated (orientation 2 to 8), dropping EXIF
  alone would turn it on its side. Those images are decoded, transposed and
  re-encoded with Pillow (JPEG with the original quantisation tables, WebP
  lossless when the source was), and the result goes through the same
  container walk, which must find nothing to drop.
- The ICC colour profile is kept (JPEG ``APP2 ICC_PROFILE``, PNG ``iCCP``,
  WebP ``ICCP``): it is colour data, and dropping it shifts the colours of a
  wide-gamut photo. Its description can name a device model; that is the one
  piece of provenance this keeps on purpose.
- HEIC/HEIF, AVIF, TIFF (and the camera raw formats built on it), JPEG XL and
  JPEG 2000 are refused. They carry the same metadata and there is no
  rewriter for them here; storing them opaque would store the GPS. The other
  types (BMP, ICO, SVG, PDF, audio, video, anything not an image) are stored
  as they came.

What this does not protect against:

- Metadata of formats that are not images: GPS in a video's ``udta`` box, an
  author in a PDF or an Office document, a photo embedded inside a PDF or a
  ZIP. Only a file whose own first bytes say it is one of the image formats
  above is touched.
- An ICO whose entries are PNGs with text chunks, and an SVG's ``<metadata>``:
  neither is a camera format, and both are stored as they came.
- What the pixels show. A street sign in the picture is not metadata.
- Rows and objects stored before this module existed. They are cleaned when a
  maintenance command moves them (``migrate_attachments``, ``rekey_attachments``),
  not otherwise.

Limits, which protect the memory of the process that decodes:

- ``max_pixels`` bounds the canvas (width times height, read from the
  container before anything is decoded) of every image, and the sum over the
  frames when an animated image has to be decoded to be rotated. A decoded
  pixel costs three to four bytes, twice while it is being transposed.
- A streamed image is held in memory to be cleaned, so it is bounded by the
  same ceiling as a buffered upload (``attachment_max_bytes_ceiling``).
"""

from __future__ import annotations

import asyncio
import enum
import io
import struct
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from sqlalchemy import LargeBinary
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator


class ImageFormat(enum.Enum):
    """The image formats this module rewrites, with the type they are stored as."""

    JPEG = "image/jpeg"
    PNG = "image/png"
    GIF = "image/gif"
    WEBP = "image/webp"

    @property
    def mime(self) -> str:
        return self.value


class RefusedFormat(enum.Enum):
    """Image formats that carry metadata this module cannot remove."""

    HEIF = "HEIC/HEIF"
    AVIF = "AVIF"
    TIFF = "TIFF"
    JPEG_XL = "JPEG XL"
    JPEG_2000 = "JPEG 2000"


class RefusalReason(enum.Enum):
    UNSUPPORTED_FORMAT = "unsupported_format"
    UNREADABLE = "unreadable"
    TOO_MANY_PIXELS = "too_many_pixels"
    TOO_LARGE = "too_large"


class ImageRefused(Exception):
    """The bytes are an image that cannot be stored. Kept free of i18n so this
    module imports nothing from the domain; the services translate it."""

    def __init__(self, reason: RefusalReason, *, format_name: str | None = None) -> None:
        self.reason = reason
        self.format_name = format_name
        super().__init__(reason.value if format_name is None else f"{reason.value}: {format_name}")


class NotStorable(TypeError):
    """Raised where bytes that did not come through ``make_storable`` were about
    to be written. A programming error, never a client error."""


_MINT = object()


class StorableBytes(bytes):
    """Bytes cleared for storage. Minted only by this module.

    ``image_mime`` is the type the content was recognised as, or None when it
    is not an image this module rewrites."""

    image_mime: str | None

    def __new__(cls, data: bytes, image_mime: str | None, mint: object) -> StorableBytes:
        if mint is not _MINT:
            raise NotStorable("StorableBytes is minted only by make_storable")
        obj = super().__new__(cls, data)
        obj.image_mime = image_mime
        return obj

    def __reduce__(self) -> Any:
        # A pickle or a copy must not be a way around the constructor: what
        # comes back is plain bytes.
        return (bytes, (bytes(self),))


def ensure_storable(data: object) -> StorableBytes:
    """The check every sink runs on what it is handed."""
    if type(data) is not StorableBytes:
        raise NotStorable(f"refusing to store {type(data).__name__}: use make_storable")
    return data


class StorableBinary(TypeDecorator[bytes]):
    """A binary column that accepts only ``StorableBytes`` (or NULL) on write.

    Reads are unaffected: what comes back from the database is plain bytes,
    because it was cleaned on the way in."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: bytes | None, dialect: Dialect) -> bytes | None:
        if value is None:
            return None
        return bytes(ensure_storable(value))


# --------------------------------------------------------------------------
# Recognising the content
# --------------------------------------------------------------------------

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# ISO base media brands of still-image files (HEIF family, AVIF, Canon CR3).
# A video's brands (isom, mp41, mp42, qt) are not here, so a video passes.
_HEIF_BRANDS = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"mif2"}
    | {b"msf1", b"crx "}
)
_AVIF_BRANDS = frozenset({b"avif", b"avis", b"avio"})


def detect(head: bytes) -> ImageFormat | RefusedFormat | None:
    """What the content is, from its first bytes (32 are enough for every
    format here except an ISO base media ``ftyp`` box, whose brand list is
    read as far as the head goes)."""
    if head[:3] == b"\xff\xd8\xff":
        return ImageFormat.JPEG
    if head[:8] == _PNG_SIGNATURE:
        return ImageFormat.PNG
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ImageFormat.GIF
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ImageFormat.WEBP
    if head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
        return RefusedFormat.TIFF
    if head[:2] == b"\xff\x0a" or head[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n":
        return RefusedFormat.JPEG_XL
    if head[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n" or head[:4] == b"\xff\x4f\xff\x51":
        return RefusedFormat.JPEG_2000
    if head[4:8] == b"ftyp":
        box_end = min(int.from_bytes(head[:4], "big"), len(head))
        brands = {head[8:12]} | {head[i : i + 4] for i in range(16, box_end - 3, 4)}
        if brands & _AVIF_BRANDS:
            return RefusedFormat.AVIF
        if brands & _HEIF_BRANDS:
            return RefusedFormat.HEIF
    return None


# How much of a stream is read before deciding whether it is an image. The
# ftyp box of a HEIC names its brands in the first few dozen bytes.
DETECT_BYTES = 64


# --------------------------------------------------------------------------
# Container walks: copy what draws the picture, drop the rest
# --------------------------------------------------------------------------


class _Malformed(Exception):
    pass


@dataclass(frozen=True)
class _Walked:
    data: bytes
    width: int
    height: int
    # The raw EXIF payload (a TIFF structure, possibly behind "Exif\0\0"),
    # kept only to read the orientation; never written anywhere.
    exif: bytes | None
    lossless: bool = False


def _u16be(b: bytes, i: int) -> int:
    if i + 2 > len(b):
        raise _Malformed
    return int.from_bytes(b[i : i + 2], "big")


def _u16le(b: bytes, i: int) -> int:
    if i + 2 > len(b):
        raise _Malformed
    return int.from_bytes(b[i : i + 2], "little")


def _u24le(b: bytes, i: int) -> int:
    if i + 3 > len(b):
        raise _Malformed
    return int.from_bytes(b[i : i + 3], "little")


def _u32le(b: bytes, i: int) -> int:
    if i + 4 > len(b):
        raise _Malformed
    return int.from_bytes(b[i : i + 4], "little")


# Start-of-frame markers: every SOFn except DHT (C4), JPG (C8) and DAC (CC).
_JPEG_SOF = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
# Tables and parameters a decoder needs: DHT, DAC, DQT, DNL, DRI.
_JPEG_TABLES = frozenset({0xC4, 0xCC, 0xDB, 0xDC, 0xDD})


def _walk_jpeg(data: bytes) -> _Walked:
    n = len(data)
    out = [b"\xff\xd8"]
    pos = 2
    width = height = 0
    exif: bytes | None = None
    saw_scan = False
    while True:
        if pos + 2 > n or data[pos] != 0xFF:
            raise _Malformed
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte before a marker
            pos += 1
            continue
        if marker == 0xD9:  # end of image; whatever follows (MPF images, trailers) is dropped
            out.append(b"\xff\xd9")
            break
        length = _u16be(data, pos + 2)
        end = pos + 2 + length
        if length < 2 or end > n:
            raise _Malformed
        payload = data[pos + 4 : end]
        if marker == 0xDA:  # start of scan: header, then entropy-coded data up to the next marker
            p = end
            while True:
                p = data.find(b"\xff", p)
                if p < 0 or p + 1 >= n:
                    raise _Malformed
                following = data[p + 1]
                if following == 0x00 or 0xD0 <= following <= 0xD7:
                    p += 2
                    continue
                if following == 0xFF:
                    p += 1
                    continue
                break
            out.append(data[pos:p])
            saw_scan = True
            pos = p
            continue
        if marker in _JPEG_SOF:
            if len(payload) < 5:
                raise _Malformed
            height, width = _u16be(payload, 1), _u16be(payload, 3)
            out.append(data[pos:end])
        elif marker in _JPEG_TABLES:
            out.append(data[pos:end])
        elif marker == 0xE0:
            # JFIF without a thumbnail stays; a JFIF thumbnail or a JFXX
            # extension goes (the density it carries is not worth a parser).
            if payload[:5] == b"JFIF\x00" and len(payload) >= 14 and payload[12:14] == b"\0\0":
                out.append(data[pos:end])
        elif marker == 0xE2:
            if payload[:12] == b"ICC_PROFILE\x00":
                out.append(data[pos:end])
        elif marker == 0xEE:
            # Adobe: the colour transform a CMYK or RGB JPEG needs to decode right.
            if payload[:5] == b"Adobe":
                out.append(data[pos:end])
        elif marker == 0xE1:
            if payload[:6] == b"Exif\x00\x00" and exif is None:
                exif = payload
        elif 0xE3 <= marker <= 0xEF or marker == 0xFE:
            pass  # APP3..APP15 and COM: dropped
        else:
            raise _Malformed
        pos = end
    if not saw_scan or width == 0 or height == 0:
        raise _Malformed
    return _Walked(b"".join(out), width, height, exif)


# Chunks that draw the picture or describe its colour. Everything else,
# text and EXIF included, is dropped. A critical chunk (upper-case first
# letter) outside this list cannot be dropped without breaking the decode,
# so it makes the file unreadable rather than silently damaged.
_PNG_KEEP = frozenset(
    {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"cHRM", b"gAMA", b"iCCP", b"sBIT", b"sRGB"}
    | {b"cICP", b"mDCV", b"cLLI", b"bKGD", b"pHYs", b"acTL", b"fcTL", b"fdAT"}
)


def _walk_png(data: bytes) -> _Walked:
    n = len(data)
    pos = 8
    out = [_PNG_SIGNATURE]
    width = height = 0
    exif: bytes | None = None
    first = True
    while True:
        if pos + 12 > n:
            raise _Malformed
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        end = pos + 12 + length
        if end > n:
            raise _Malformed
        if first:
            if ctype != b"IHDR" or length < 8:
                raise _Malformed
            width = int.from_bytes(data[pos + 8 : pos + 12], "big")
            height = int.from_bytes(data[pos + 12 : pos + 16], "big")
            first = False
        if ctype in _PNG_KEEP:
            out.append(data[pos:end])
        elif ctype == b"eXIf":
            if exif is None:
                exif = data[pos + 8 : end - 4]
        elif ctype[:1].isupper():
            raise _Malformed
        pos = end
        if ctype == b"IEND":
            break
    if width == 0 or height == 0:
        raise _Malformed
    return _Walked(b"".join(out), width, height, exif)


def _gif_skip_subblocks(data: bytes, p: int) -> int:
    n = len(data)
    while True:
        if p >= n:
            raise _Malformed
        size = data[p]
        p += 1
        if size == 0:
            return p
        p += size


_GIF_LOOP_APPS = (b"NETSCAPE2.0", b"ANIMEXTS1.0")


def _walk_gif(data: bytes) -> _Walked:
    n = len(data)
    if n < 13:
        raise _Malformed
    width, height = _u16le(data, 6), _u16le(data, 8)
    packed = data[10]
    pos = 13
    if packed & 0x80:
        pos += 3 * (2 ** ((packed & 0x07) + 1))
    if pos > n:
        raise _Malformed
    out = [data[:pos]]
    frames = 0
    while True:
        if pos >= n:
            raise _Malformed
        block = data[pos]
        if block == 0x3B:  # trailer; anything after it is dropped
            out.append(b";")
            break
        if block == 0x2C:  # image descriptor, optional local colour table, LZW data
            if pos + 10 > n:
                raise _Malformed
            local = data[pos + 9]
            end = pos + 10
            if local & 0x80:
                end += 3 * (2 ** ((local & 0x07) + 1))
            end = _gif_skip_subblocks(data, end + 1)
            out.append(data[pos:end])
            frames += 1
        elif block == 0x21:  # extension
            if pos + 2 > n:
                raise _Malformed
            label = data[pos + 1]
            end = _gif_skip_subblocks(data, pos + 2)
            keep = label == 0xF9 or (
                label == 0xFF and data[pos + 2] == 11 and data[pos + 3 : pos + 14] in _GIF_LOOP_APPS
            )
            # Dropped: comments (FE), plain text (01), and every other
            # application extension, XMP and the GIF ICC extension among them.
            if keep:
                out.append(data[pos:end])
        else:
            raise _Malformed
        pos = end
    if frames == 0 or width == 0 or height == 0:
        raise _Malformed
    return _Walked(b"".join(out), width, height, None)


def _riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if len(payload) % 2 else b""
    return fourcc + struct.pack("<I", len(payload)) + payload + pad


def _riff_chunks(data: bytes, start: int, stop: int) -> list[tuple[bytes, bytes]]:
    chunks: list[tuple[bytes, bytes]] = []
    pos = start
    while pos < stop:
        if pos + 8 > stop:
            raise _Malformed
        fourcc = data[pos : pos + 4]
        size = _u32le(data, pos + 4)
        end = pos + 8 + size
        if end > stop:
            raise _Malformed
        chunks.append((fourcc, data[pos + 8 : end]))
        pos = end + (size % 2)
    return chunks


_WEBP_FRAME_DATA = frozenset({b"ALPH", b"VP8 ", b"VP8L"})
_WEBP_KEEP = _WEBP_FRAME_DATA | {b"VP8X", b"ANIM", b"ANMF", b"ICCP"}
_VP8X_EXIF = 0x08
_VP8X_XMP = 0x04


def _vp8_size(payload: bytes) -> tuple[int, int]:
    if len(payload) < 10 or payload[3:6] != b"\x9d\x01\x2a":
        raise _Malformed
    return _u16le(payload, 6) & 0x3FFF, _u16le(payload, 8) & 0x3FFF


def _vp8l_size(payload: bytes) -> tuple[int, int]:
    if len(payload) < 5 or payload[0] != 0x2F:
        raise _Malformed
    bits = _u32le(payload, 1)
    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1


def _walk_webp(data: bytes) -> _Walked:
    riff_end = 8 + _u32le(data, 4)
    if riff_end > len(data):
        raise _Malformed
    out: list[bytes] = []
    width = height = 0
    exif: bytes | None = None
    lossless = False
    for fourcc, payload in _riff_chunks(data, 12, riff_end):
        if fourcc == b"VP8X":
            if len(payload) < 10:
                raise _Malformed
            flags = payload[0] & ~(_VP8X_EXIF | _VP8X_XMP)
            width, height = _u24le(payload, 4) + 1, _u24le(payload, 7) + 1
            out.append(_riff_chunk(fourcc, bytes([flags]) + payload[1:]))
        elif fourcc == b"ANMF":
            if len(payload) < 16:
                raise _Malformed
            frame_chunks = _riff_chunks(payload, 16, len(payload))
            # An animation's bitstreams live inside its frames.
            lossless = lossless or any(c == b"VP8L" for c, _ in frame_chunks)
            inner = [_riff_chunk(c, p) for c, p in frame_chunks if c in _WEBP_FRAME_DATA]
            out.append(_riff_chunk(fourcc, payload[:16] + b"".join(inner)))
        elif fourcc in _WEBP_KEEP:
            if fourcc == b"VP8 " and not width:
                width, height = _vp8_size(payload)
            elif fourcc == b"VP8L":
                lossless = True
                if not width:
                    width, height = _vp8l_size(payload)
            out.append(_riff_chunk(fourcc, payload))
        elif fourcc == b"EXIF" and exif is None:
            exif = payload
    if width == 0 or height == 0:
        raise _Malformed
    body = b"".join(out)
    rebuilt = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
    return _Walked(rebuilt, width, height, exif, lossless)


_WALKERS: dict[ImageFormat, Callable[[bytes], _Walked]] = {
    ImageFormat.JPEG: _walk_jpeg,
    ImageFormat.PNG: _walk_png,
    ImageFormat.GIF: _walk_gif,
    ImageFormat.WEBP: _walk_webp,
}


# --------------------------------------------------------------------------
# Orientation: the one case that needs the pixels
# --------------------------------------------------------------------------


def _orientation(exif: bytes) -> int:
    """EXIF orientation (1..8), or 1 when absent or unreadable: a value this
    cannot read is dropped with the rest of the block, as a viewer that
    cannot read it would ignore it."""
    from PIL import Image

    raw = exif[6:] if exif[:6] == b"Exif\x00\x00" else exif
    try:
        parsed = Image.Exif()
        parsed.load(raw)
        value = parsed.get(0x0112, 1)
    except Exception:
        return 1
    return value if isinstance(value, int) and 1 <= value <= 8 else 1


_PIL_FORMAT = {
    ImageFormat.JPEG: "JPEG",
    ImageFormat.PNG: "PNG",
    ImageFormat.WEBP: "WEBP",
}


def _transpose_method(orientation: int) -> Any:
    from PIL import Image

    return {
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90,
    }[orientation]


def _rotate(fmt: ImageFormat, walked: _Walked, orientation: int, max_pixels: int) -> bytes:
    """Decode the already-walked bytes, apply the orientation to the pixels and
    encode them again. Only what is passed explicitly reaches the encoder:
    each frame's ``info`` is emptied first, because Pillow's JPEG encoder
    copies a comment from it (measured with Pillow 12.2)."""
    from PIL import Image, JpegImagePlugin

    method = _transpose_method(orientation)
    try:
        with Image.open(io.BytesIO(walked.data), formats=[_PIL_FORMAT[fmt]]) as im:
            if im.size != (walked.width, walked.height):
                raise _Malformed
            n_frames = int(getattr(im, "n_frames", 1))
            if walked.width * walked.height * n_frames > max_pixels:
                raise ImageRefused(RefusalReason.TOO_MANY_PIXELS)
            icc = im.info.get("icc_profile")
            loop = im.info.get("loop", 0)
            frames = []
            durations = []
            for index in range(n_frames):
                im.seek(index)
                durations.append(int(im.info.get("duration", 0) or 0))
                frame = im.transpose(method)
                transparency = im.info.get("transparency")
                frame.info = {}
                if transparency is not None:
                    frame.info["transparency"] = transparency
                frames.append(frame)
            options: dict[str, Any] = {}
            if icc:
                options["icc_profile"] = icc
            if fmt is ImageFormat.JPEG:
                options["qtables"] = im.quantization  # type: ignore[attr-defined]  # JpegImageFile
                sampling = JpegImagePlugin.get_sampling(im)
                if sampling != -1:
                    options["subsampling"] = sampling
            elif fmt is ImageFormat.WEBP:
                options["lossless"] = walked.lossless
                if not walked.lossless:
                    options["quality"] = 90
            if fmt is ImageFormat.PNG and "transparency" in frames[0].info:
                options["transparency"] = frames[0].info["transparency"]
            if n_frames > 1:
                options.update(
                    save_all=True, append_images=frames[1:], duration=durations, loop=loop
                )
            buffer = io.BytesIO()
            frames[0].save(buffer, _PIL_FORMAT[fmt], **options)
    except (ImageRefused, _Malformed):
        raise
    except Exception as exc:
        raise _Malformed from exc
    return buffer.getvalue()


# --------------------------------------------------------------------------
# The one entry point
# --------------------------------------------------------------------------


def make_storable(data: bytes, *, max_pixels: int) -> StorableBytes:
    """The bytes to store for ``data``. Synchronous and CPU-bound on images:
    callers in the event loop use :func:`scrub`."""
    kind = detect(data[:DETECT_BYTES])
    if kind is None:
        return StorableBytes(data, None, _MINT)
    if isinstance(kind, RefusedFormat):
        raise ImageRefused(RefusalReason.UNSUPPORTED_FORMAT, format_name=kind.value)
    walk = _WALKERS[kind]
    try:
        walked = walk(data)
    except _Malformed as exc:
        raise ImageRefused(RefusalReason.UNREADABLE) from exc
    if walked.width * walked.height > max_pixels:
        raise ImageRefused(RefusalReason.TOO_MANY_PIXELS)
    cleaned = walked.data
    orientation = _orientation(walked.exif) if walked.exif is not None else 1
    if orientation != 1:
        try:
            rotated = _rotate(kind, walked, orientation, max_pixels)
            again = walk(rotated)
        except _Malformed as exc:
            raise ImageRefused(RefusalReason.UNREADABLE) from exc
        # The encoder's output must already be clean: if the walk would drop
        # anything from it, the encoder wrote something nobody passed it.
        if again.data != rotated or again.exif is not None:
            raise RuntimeError(f"the {kind.name} encoder wrote metadata into a rotated image")
        cleaned = rotated
    return StorableBytes(cleaned, kind.mime, _MINT)


# Images are walked and, when rotated, decoded in a pool of their own, so a
# large photo never occupies the default executor the rest of the process
# shares. Two workers: two concurrent 50-megapixel rotations are the memory
# this is sized for. Work waiting here is bounded by its callers, each of
# which holds a database connection for the request, so the connection pool
# is the bound on the queue; a caller's request deadline ends its wait.
_SCRUB_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="image-scrub")


async def scrub(data: bytes, *, max_pixels: int) -> StorableBytes:
    """:func:`make_storable` off the event loop. Content that is not an image
    is minted inline: there is nothing to compute."""
    if detect(data[:DETECT_BYTES]) is None:
        return StorableBytes(data, None, _MINT)
    return await asyncio.wrap_future(_SCRUB_POOL.submit(make_storable, data, max_pixels=max_pixels))


class StorableStream:
    """A chunk stream cleared for storage. Minted only by :func:`storable_stream`.

    ``image_mime`` is set when the stream was an image, which was then read
    whole, cleaned, and is replayed as one chunk; a stream that is not an
    image is passed through chunk by chunk, never held in memory. ``head`` is
    the start of what will be stored, for a caller that sniffs its type."""

    def __init__(
        self, chunks: AsyncIterator[bytes], head: bytes, image_mime: str | None, mint: object
    ) -> None:
        if mint is not _MINT:
            raise NotStorable("StorableStream is minted only by storable_stream")
        self._chunks = chunks
        self.head = head
        self.image_mime = image_mime

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks


def ensure_storable_stream(stream: object) -> StorableStream:
    if type(stream) is not StorableStream:
        raise NotStorable(f"refusing to stream {type(stream).__name__}: use storable_stream")
    return stream


async def storable_stream(
    chunks: AsyncIterator[bytes],
    *,
    max_image_bytes: int,
    max_pixels: int,
    head_bytes: int = DETECT_BYTES,
) -> StorableStream:
    """Read the head of ``chunks`` (at least ``head_bytes``) to decide what it
    is. An image is read whole (refused past ``max_image_bytes``), cleaned and
    replayed; anything else is replayed as it arrives."""
    it = chunks.__aiter__()
    taken: list[bytes] = []
    size = 0
    while size < max(head_bytes, DETECT_BYTES):
        try:
            chunk = await it.__anext__()
        except StopAsyncIteration:
            break
        taken.append(chunk)
        size += len(chunk)
    head = b"".join(taken)
    if detect(head[:DETECT_BYTES]) is None:

        async def passthrough() -> AsyncIterator[bytes]:
            for piece in taken:
                yield piece
            async for piece in it:
                yield piece

        return StorableStream(passthrough(), head, None, _MINT)
    buffer = bytearray(head)
    if len(buffer) > max_image_bytes:
        raise ImageRefused(RefusalReason.TOO_LARGE)
    async for piece in it:
        buffer.extend(piece)
        if len(buffer) > max_image_bytes:
            raise ImageRefused(RefusalReason.TOO_LARGE)
    cleaned = await scrub(bytes(buffer), max_pixels=max_pixels)

    async def single() -> AsyncIterator[bytes]:
        yield bytes(cleaned)

    return StorableStream(single(), bytes(cleaned[:head_bytes]), cleaned.image_mime, _MINT)
