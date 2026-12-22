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
  colour are kept, each held to the form its specification gives it (a label
  is not evidence of what follows it), and everything else is dropped. That
  drops EXIF (and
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
- HEIC/HEIF, AVIF, TIFF, JPEG XL, JPEG XR, JPEG 2000, camera raw files,
  Photoshop files and OpenEXR are refused. They carry the same metadata and there is no
  rewriter for them here; storing them opaque would store the GPS. The other
  types (BMP, ICO, SVG, PDF, audio, video, anything not an image) are stored
  as they came.

What this does not protect against:

- Metadata of formats that are not images: GPS in a video's ``udta`` box, an
  author in a PDF or an Office document, a photo embedded inside a PDF or a
  ZIP. Only a file whose own first bytes say it is one of the image formats
  above is touched.
- A picture format this module does not name: it is told by its first bytes,
  and one that is in neither list above is stored as it came.
- An ICO whose entries are PNGs with text chunks, and an SVG's ``<metadata>``:
  neither is a camera format, and both are stored as they came.
- What the pixels show. A street sign in the picture is not metadata.
- Bytes hidden inside the picture data (after the last coded block of a scan or
  of a compressed stream) or inside a colour profile. No camera or editor
  writes metadata there, and finding it needs a full decode.
- Bytes in a table or a field that is kept and that the picture does not use:
  palette entries no pixel names (up to 765 bytes in each GIF colour table and
  in a PNG ``PLTE``), a JPEG table no scan reads, the transparent index of a
  GIF control whose flag is off. Clearing the entries needs every pixel
  decoded, and Pillow paints one no pixel names when a GIF frame is disposed
  to its background.
- A picture the walk cannot keep as each of its readers draws it is refused
  rather than changed, so some files a browser shows are not stored.
- Rows and objects stored before this module existed. They are cleaned when a
  maintenance command moves them (``migrate_attachments``, ``rekey_attachments``),
  not otherwise.

Limits, which protect the memory and the time of the process that decodes:

- ``max_pixels`` bounds the canvas (width times height, read from the
  container before anything is decoded) of every image, and the sum over the
  frames when an animated image has to be decoded to be rotated, each frame
  counted for at least ``_FRAME_MIN_PIXELS``. A decoded
  pixel costs three to four bytes, twice while it is being transposed.
- ``_MAX_DECODE_PASSES`` and ``_MAX_PIECES`` bound the time, which the canvas
  does not: a small file can draw the same picture thousands of times.
- A streamed image is held in memory to be cleaned, so it is bounded by the
  same ceiling as a buffered upload (``attachment_max_bytes_ceiling``).
"""

from __future__ import annotations

import asyncio
import enum
import io
import re
import struct
import zlib
from collections.abc import AsyncIterator, Callable, Iterator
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
    JPEG_XR = "JPEG XR"
    JPEG_2000 = "JPEG 2000"
    CAMERA_RAW = "camera RAW"
    PHOTOSHOP = "Photoshop"
    OPENEXR = "OpenEXR"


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
    _minted: object

    def __new__(cls, data: bytes, image_mime: str | None, mint: object) -> StorableBytes:
        if mint is not _MINT:
            raise NotStorable("StorableBytes is minted only by make_storable")
        obj = super().__new__(cls, data)
        obj.image_mime = image_mime
        # ``bytes.__new__`` skips this constructor: ``ensure_storable`` looks
        # for the mark as well as for the type.
        obj._minted = mint
        return obj

    def __reduce__(self) -> Any:
        # A pickle or a copy must not be a way around the constructor: what
        # comes back is plain bytes.
        return (bytes, (bytes(self),))


def ensure_storable(data: object) -> StorableBytes:
    """The check every sink runs on what it is handed."""
    if type(data) is not StorableBytes or getattr(data, "_minted", None) is not _MINT:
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
# ``miaf`` is the profile a still-image file may name alone; avci, avcs, jpeg
# and j2ki say how its picture is coded.
# A video's brands (isom, mp41, mp42, qt) are not here, so a video passes.
_HEIF_BRANDS = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"mif2"}
    | {b"msf1", b"crx ", b"miaf", b"avci", b"avcs", b"jpeg", b"jpgs", b"j2ki"}
)
_AVIF_BRANDS = frozenset({b"avif", b"avis", b"avio"})
# Camera raw files that are not a plain TIFF by their first bytes: Olympus and
# Panasonic write a TIFF behind a magic of their own, the others a container
# of their own with an EXIF block or a JPEG that has one inside. The rest
# (CR2, NEF, ARW, DNG, PEF, SRW) open like any TIFF, and CR3 by its brand.
_RAW_MAGIC = (
    b"IIRO",  # Olympus ORF
    b"IIRS",
    b"MMOR",
    b"IIU\x00",  # Panasonic RW2, Leica RWL
    b"FUJIFILMCCD-RAW",  # Fujifilm RAF
    b"\x00MRM",  # Minolta MRW
    b"II\x1a\x00\x00\x00HEAPCCDR",  # Canon CRW
    b"FOVb",  # Sigma X3F
)


# How much of a stream is read before deciding whether it is an image, unless
# it opens with an ``ftyp`` box, which is then read whole.
DETECT_BYTES = 64
# The longest ``ftyp`` box read for its brands: a thousand of them, where a
# camera or a phone writes fewer than ten. A longer one is refused, because a
# still-image brand could sit in the part that was not read.
_FTYP_MAX_BYTES = 4096


def _ftyp_box(head: bytes) -> tuple[int, int] | None:
    """Where the brands of an ISO base media file start and where its ``ftyp``
    box ends, or None when the content does not open with one."""
    if head[4:8] != b"ftyp":
        return None
    size = int.from_bytes(head[:4], "big")
    if size == 1:  # the size is in the next eight bytes
        return 16, int.from_bytes(head[8:16], "big")
    if size == 0:  # the box runs to the end of the file, so it holds no picture
        return 8, _FTYP_MAX_BYTES
    return 8, size


def detect_length(head: bytes) -> int:
    """How many bytes :func:`detect` needs, told from the first
    ``DETECT_BYTES``."""
    box = _ftyp_box(head)
    return DETECT_BYTES if box is None else max(DETECT_BYTES, min(box[1], _FTYP_MAX_BYTES))


def detect(head: bytes) -> ImageFormat | RefusedFormat | None:
    """What the content is, from its first :func:`detect_length` bytes.
    Raises ``ImageRefused`` for an ``ftyp`` box too long to be read."""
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
    if head.startswith(_RAW_MAGIC):
        return RefusedFormat.CAMERA_RAW
    if head[:4] in (b"II\xbc\x00", b"II\xbc\x01"):
        return RefusedFormat.JPEG_XR
    if head[:6] in (b"8BPS\x00\x01", b"8BPS\x00\x02"):
        return RefusedFormat.PHOTOSHOP
    if head[:4] == b"\x76\x2f\x31\x01":
        return RefusedFormat.OPENEXR
    if head[:2] == b"\xff\x0a" or head[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n":
        return RefusedFormat.JPEG_XL
    if head[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n" or head[:4] == b"\xff\x4f\xff\x51":
        return RefusedFormat.JPEG_2000
    box = _ftyp_box(head)
    if box is not None:
        start, end = box
        # The major brand, its version, then the compatible brands. The
        # version is read as a brand too: it is a number and matches none.
        stop = min(end, _FTYP_MAX_BYTES, len(head))
        brands = {head[i : i + 4] for i in range(start, stop - 3, 4)}
        if brands & _AVIF_BRANDS:
            return RefusedFormat.AVIF
        if brands & _HEIF_BRANDS:
            return RefusedFormat.HEIF
        if end > _FTYP_MAX_BYTES:
            raise ImageRefused(RefusalReason.UNREADABLE)
    return None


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
    # What decoding costs, in samples written: a progressive JPEG writes the
    # whole picture again at every scan. None where one pass draws it.
    decode_samples: int | None = None
    # How many frames an animation has, as pieces of the file: 1 for a still.
    frames: int = 1


# How many pieces (segments, chunks, sub-blocks) one image may be made of.
# Each costs one turn of a Python loop, about 0.2 microseconds for a GIF
# sub-block and under 2 for a chunk, whatever it holds, so the count is the
# time. A 100 MB GIF of full sub-blocks has 400,000; without the limit the
# same file in one-byte sub-blocks took 8 s.
_MAX_PIECES = 1_000_000


class _Pieces:
    """Counts the pieces of one image, and refuses past ``_MAX_PIECES``."""

    def __init__(self) -> None:
        self.left = _MAX_PIECES

    def one(self) -> None:
        self.left -= 1
        if self.left < 0:
            raise _Malformed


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


# The largest colour profile unpacked from a PNG. A display or camera profile
# is a few kilobytes, a press profile up to about 2 MB.
_ICC_MAX_BYTES = 8 * 1024 * 1024


def _icc_profile(raw: bytes) -> bytes | None:
    """The colour profile at the start of ``raw``, cut at the length its own
    header declares, or None when it is not one: the label of a segment is
    not evidence of what it carries."""
    if len(raw) < 132 or raw[36:40] != b"acsp":
        return None
    size = int.from_bytes(raw[:4], "big")
    return raw[:size] if 132 <= size <= len(raw) else None


# Start-of-frame markers: every SOFn except DHT (C4), JPG (C8) and DAC (CC).
_JPEG_SOF = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_JPEG_PROGRESSIVE = frozenset({0xC2, 0xC6, 0xCA, 0xCE})
# Tables and parameters a decoder needs: DHT, DAC, DQT, DNL, DRI.
_JPEG_TABLES = frozenset({0xC4, 0xCC, 0xDB, 0xDC, 0xDD})
# The end of entropy-coded data: FF followed by anything but a stuffed zero, a
# restart marker or a fill byte. Searched a window at a time, because one
# search holds the interpreter for its whole length.
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_JPEG_SEARCH_WINDOW = 1024 * 1024
_ICC_LABEL = b"ICC_PROFILE\x00"
_ICC_SEGMENT_BYTES = 0xFFFF - 2 - len(_ICC_LABEL) - 2


def _jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + struct.pack(">H", len(payload) + 2) + payload


def _jpeg_scan_end(data: bytes, start: int) -> int:
    n = len(data)
    while start + 1 < n:
        stop = min(start + _JPEG_SEARCH_WINDOW, n)
        found = _JPEG_MARKER.search(data, start, stop)
        if found is not None:
            return found.start()
        start = stop - 1  # an FF closing the window is read with what follows it
    raise _Malformed


def _jpeg_tables_are_exact(marker: int, payload: bytes) -> bool:
    """Whether the tables fill their segment to the last byte, as a decoder
    requires: bytes after the last table are not a table."""
    n = len(payload)
    p = 0
    if marker == 0xDB:  # quantisation: 64 values of one or two bytes each
        while p < n:
            if payload[p] >> 4 > 1:
                return False
            p += 1 + 64 * (1 + (payload[p] >> 4))
        return p == n
    if marker == 0xC4:  # Huffman: sixteen counts, then that many symbols
        while p < n:
            if p + 17 > n:
                return False
            p += 17 + sum(payload[p + 1 : p + 17])
        return p == n
    if marker == 0xCC:  # arithmetic conditioning: a table and its value, 8 tables
        return n % 2 == 0 and n <= 16 and all(t & 0xEC == 0 for t in payload[::2])
    return n == 2  # DNL, DRI


def _jpeg_place_icc(out: list[bytes], parts: list[tuple[int, bytes]]) -> None:
    """Keep the colour profile whose segments stand in ``out`` at the indexes
    of ``parts``. Segments that hold exactly one profile stay as they are; a
    profile with something after it is written again without it; what is not
    a profile goes."""
    ordered = sorted(parts, key=lambda part: part[1][0])
    joined = b"".join(body[2:] for _, body in ordered)
    in_sequence = [body[0] for _, body in ordered] == list(range(1, len(ordered) + 1))
    counted = all(body[1] == len(ordered) for _, body in ordered)
    profile = _icc_profile(joined) if in_sequence and counted else None
    if profile == joined:
        return
    for index, _ in parts:
        out[index] = b""
    if profile is not None:
        pieces = [
            profile[i : i + _ICC_SEGMENT_BYTES] for i in range(0, len(profile), _ICC_SEGMENT_BYTES)
        ]
        out[parts[0][0]] = b"".join(
            _jpeg_segment(0xE2, _ICC_LABEL + bytes((k, len(pieces))) + piece)
            for k, piece in enumerate(pieces, start=1)
        )


def _jpeg_relabel(out: list[bytes], labelled: dict[int, int], marker: int) -> None:
    if marker in labelled:
        out[labelled[marker]] = b""
    labelled[marker] = len(out)


class _JpegScans:
    """Which scans a picture still has room for. A scan past them is drawn by
    no decoder, so it could hold anything.

    A sequential picture gives each component one scan. A progressive one
    sends each coefficient of a component once at some precision, then one bit
    more at a time: a scan may only begin what was not begun, or take the next
    bit of what was."""

    def __init__(self, *, progressive: bool) -> None:
        self._progressive = progressive
        self._bits: dict[tuple[int, int], int] = {}

    def admits(self, header: bytes) -> bool:
        first, last, precision = header[-3:]
        named = header[1:-3:2]
        if len(set(named)) != len(named):
            return False
        if not self._progressive:
            first, last, precision = 0, 0, 0
        elif last > 63 or first > last or (first == 0) != (last == 0):
            return False
        elif first and len(named) != 1:
            return False
        before, bits = precision >> 4, precision & 15
        if before and bits != before - 1:
            return False
        for key in ((c, k) for c in named for k in range(first, last + 1)):
            if self._bits.get(key) != (before or None):
                return False
            self._bits[key] = bits
        return True


def _walk_jpeg(data: bytes) -> _Walked:
    n = len(data)
    out = [b"\xff\xd8"]
    pos = 2
    width = height = 0
    exif: bytes | None = None
    icc: list[tuple[int, bytes]] = []
    # Component id to the share of the picture's samples it holds.
    components: dict[int, float] = {}
    progress = _JpegScans(progressive=False)
    # A decoder applies the last JFIF and the last Adobe label: where each
    # stands in ``out``, so that one before it can go.
    labelled: dict[int, int] = {}
    samples = 0.0
    # Where in ``out`` the tables are that no scan has followed yet.
    unused: list[int] = []
    pieces = _Pieces()
    while True:
        pieces.one()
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
            count = payload[0] if payload else 0
            if count == 0 or len(payload) != 4 + 2 * count:
                raise _Malformed
            for component in payload[1 : 1 + 2 * count : 2]:
                if component not in components:
                    raise _Malformed
                samples += components[component] * width * height
            if not progress.admits(payload):
                raise _Malformed
            end = _jpeg_scan_end(data, end)
            out.append(data[pos:end])
            unused.clear()
        elif marker in _JPEG_SOF:
            count = payload[5] if len(payload) > 5 else 0
            if components or count == 0 or len(payload) != 6 + 3 * count:
                raise _Malformed
            height, width = _u16be(payload, 1), _u16be(payload, 3)
            sampling = {payload[i]: payload[i + 1] for i in range(6, len(payload), 3)}
            widest = max(v >> 4 for v in sampling.values()) * max(v & 15 for v in sampling.values())
            if widest == 0:
                raise _Malformed
            components = {c: (v >> 4) * (v & 15) / widest for c, v in sampling.items()}
            progress = _JpegScans(progressive=marker in _JPEG_PROGRESSIVE)
            out.append(data[pos:end])
        elif marker in _JPEG_TABLES:
            if not _jpeg_tables_are_exact(marker, payload):
                raise _Malformed
            unused.append(len(out))
            out.append(data[pos:end])
        elif marker == 0xE0:
            # JFIF without a thumbnail stays, its fourteen bytes and no more; a
            # JFIF thumbnail or a JFXX extension goes (the density it carries
            # is not worth a parser).
            jfif = payload[:5] == b"JFIF\x00" and len(payload) >= 14
            if jfif and payload[12:14] == b"\0\0":
                _jpeg_relabel(out, labelled, marker)
                out.append(_jpeg_segment(marker, payload[:14]))
        elif marker == 0xE2:
            if payload[:12] == _ICC_LABEL and len(payload) >= 14:
                icc.append((len(out), payload[12:]))
                out.append(data[pos:end])
        elif marker == 0xEE:
            # Adobe: the colour transform a CMYK or RGB JPEG needs to decode
            # right, in the last of its twelve bytes.
            if payload[:5] == b"Adobe" and len(payload) >= 12:
                _jpeg_relabel(out, labelled, marker)
                out.append(_jpeg_segment(marker, payload[:12]))
        elif marker == 0xE1:
            if payload[:6] == b"Exif\x00\x00" and exif is None:
                exif = payload
        elif 0xE3 <= marker <= 0xEF or marker == 0xFE:
            pass  # APP3..APP15 and COM: dropped
        else:
            raise _Malformed
        pos = end
    if samples == 0:  # no scan, or a frame with no area
        raise _Malformed
    for index in unused:
        out[index] = b""
    if icc:
        _jpeg_place_icc(out, icc)
    return _Walked(b"".join(out), width, height, exif, decode_samples=int(samples))


# The channels of a picture, by its colour type: grey, colour, palette, grey
# with alpha, colour with alpha. The bit depths each allows are beside them.
_PNG_CHANNELS = {0: 1, 2: 3, 3: 3, 4: 2, 6: 4}
_PNG_DEPTHS = {
    0: frozenset({1, 2, 4, 8, 16}),
    2: frozenset({8, 16}),
    3: frozenset({1, 2, 4, 8}),
    4: frozenset({8, 16}),
    6: frozenset({8, 16}),
}
# Ancillary chunks whose length does not depend on the picture.
_PNG_FIXED = {
    b"cHRM": 32,
    b"gAMA": 4,
    b"sRGB": 1,
    b"cICP": 4,
    b"mDCV": 24,
    b"cLLI": 8,
    b"pHYs": 9,
}
# What a decoder needs to show the colours as meant, beside the profile.
_PNG_COLOUR = frozenset({b"cHRM", b"gAMA", b"sRGB", b"cICP", b"mDCV", b"cLLI"})


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload)
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


def _png_icc(chunk: bytes) -> bytes:
    """An ``iCCP`` chunk that holds one colour profile and nothing else: as it
    came when it already does, written again when something follows the
    profile, empty when there is no profile in it."""
    name, separator, rest = chunk[8:-4].partition(b"\x00")
    if not separator or not 1 <= len(name) <= 79 or rest[:1] != b"\x00":
        return b""
    unpacker = zlib.decompressobj()
    try:
        raw = unpacker.decompress(rest[1:], _ICC_MAX_BYTES)
    except zlib.error:
        return b""
    profile = _icc_profile(raw)
    if profile is None:
        return b""
    if unpacker.eof and not unpacker.unused_data and profile == raw:
        return chunk
    return _png_chunk(b"iCCP", name + b"\x00\x00" + zlib.compress(profile))


def _png_chunks(data: bytes, pieces: _Pieces) -> Iterator[tuple[bytes, bytes, bytes]]:
    """(type, payload, whole chunk) of each chunk, ``IEND`` included and last;
    what follows it is dropped."""
    pos = 8
    ctype = b""
    while ctype != b"IEND":
        pieces.one()
        if pos + 12 > len(data):
            raise _Malformed
        end = pos + 12 + int.from_bytes(data[pos : pos + 4], "big")
        if end > len(data):
            raise _Malformed
        ctype = data[pos + 4 : pos + 8]
        yield ctype, data[pos + 8 : end - 4], data[pos:end]
        pos = end


@dataclass(frozen=True)
class _PngHeader:
    width: int
    height: int
    depth: int
    colour: int


def _png_header(payload: bytes) -> _PngHeader:
    if len(payload) != 13:
        raise _Malformed
    width, height, depth, colour, compression, filters, interlace = struct.unpack(
        ">IIBBBBB", payload
    )
    if depth not in _PNG_DEPTHS.get(colour, ()) or compression or filters or interlace > 1:
        raise _Malformed
    if width == 0 or height == 0:
        raise _Malformed
    return _PngHeader(width, height, depth, colour)


def _png_ancillary_fits(ctype: bytes, length: int, header: _PngHeader, palette: int) -> bool:
    """Whether an ancillary chunk has the length its specification gives it in
    this picture, and so can be what its name says."""
    if ctype == b"tRNS":
        if header.colour == 3:
            return 1 <= length <= palette
        return length == {0: 2, 2: 6}.get(header.colour)
    if ctype == b"bKGD":
        return length == {0: 2, 4: 2, 2: 6, 6: 6, 3: 1}[header.colour]
    if ctype == b"sBIT":
        return length == _PNG_CHANNELS[header.colour]
    return length == _PNG_FIXED.get(ctype)


def _walk_png(data: bytes) -> _Walked:
    """Keep what the picture is made of, in the one order the specification
    allows: header, what describes the picture, the picture, its frames, end.

    A chunk that a decoder needs and that is out of its place makes the file
    unreadable. A chunk that no decoder draws is dropped whatever its label:
    an ancillary one after the picture, of another length or a second time; a
    palette in a picture without one; frames when there is no animation, or
    past the number it declares. A transparency that some decoders draw and
    others do not makes the file refused, since dropping it or keeping it
    would change the picture for some of them."""
    chunks = _png_chunks(data, _Pieces())
    first, payload, whole = next(chunks)
    if first != b"IHDR":
        raise _Malformed
    header = _png_header(payload)
    out = [_PNG_SIGNATURE, whole]
    exif: bytes | None = None
    seen: set[bytes] = set()
    palette = declared = 0
    transparent = False
    # The picture is one run of IDAT; ``closed`` when another chunk ends it.
    pictured = closed = False
    # Frames of the animation, and whether the last one has its pixels: a
    # frame before the picture is drawn from it.
    frames = 0
    filled = True
    surplus = False
    for ctype, payload, whole in chunks:
        if ctype != b"IDAT" and pictured:
            closed = True
        if ctype == b"IDAT":
            if closed or (header.colour == 3 and not palette):
                raise _Malformed
            pictured = filled = True
            out.append(whole)
        elif ctype == b"IHDR":
            raise _Malformed
        elif ctype == b"PLTE":
            colours, broken = divmod(len(payload), 3)
            if broken or not 1 <= colours <= 256:
                raise _Malformed
            if header.colour == 3:  # elsewhere it is a suggestion, or forbidden
                if palette or pictured:
                    raise _Malformed
                # Entries past what the depth can name are ignored by libpng.
                palette = min(colours, 1 << header.depth)
                out.append(
                    whole if palette == colours else _png_chunk(ctype, payload[: 3 * palette])
                )
        elif ctype == b"acTL":
            if len(payload) != 8:
                raise _Malformed
            if not pictured and not declared:
                declared = int.from_bytes(payload[:4], "big")
                if declared:
                    out.append(whole)
        elif ctype == b"fcTL":
            if frames < declared:
                if not filled or len(payload) != 26 or (frames and not pictured):
                    raise _Malformed
                if not _png_frame_fits(payload, header, whole_canvas=not pictured):
                    raise _Malformed
                frames += 1
                filled = False
                out.append(whole)
            else:
                surplus = True
        elif ctype == b"fdAT":
            if declared and not surplus:
                if not frames or not pictured or len(payload) < 4:
                    raise _Malformed
                filled = True
                out.append(whole)
        elif ctype == b"eXIf":
            if exif is None:
                exif = payload
        elif ctype == b"tRNS" and header.colour in (0, 2, 3):
            # Readers agree on one transparency only: alone, between the
            # palette and the picture, of its length. Measured on Chrome 159,
            # Firefox 153 (libpng), ImageMagick 7.1 (libpng 1.6.48) and
            # Pillow 12.2: a second one is read first by the browsers and
            # last by Pillow; one after the picture or before the palette
            # only by Pillow; one longer than the palette, or of another
            # length beside a palette, by Chrome and Pillow and not by
            # libpng. Keeping it or dropping it changes the picture for
            # some of them, so the file is refused. No PNG with a tRNS among
            # this machine's 4,483 is.
            if (
                transparent
                or pictured
                or not _png_ancillary_fits(ctype, len(payload), header, palette)
            ):
                raise _Malformed
            transparent = True
            out.append(whole)
        elif ctype == b"IEND":
            if payload:
                raise _Malformed
            out.append(whole)
        elif ctype[:1].isupper():
            raise _Malformed
        elif not pictured and ctype not in seen:
            if ctype == b"iCCP":
                out.append(_png_icc(whole))
            elif _png_ancillary_fits(ctype, len(payload), header, palette):
                out.append(whole)
            seen.add(ctype)
    if not pictured or not filled or frames != declared:
        raise _Malformed
    return _Walked(b"".join(out), header.width, header.height, exif, frames=max(1, frames))


def _png_frame_fits(payload: bytes, header: _PngHeader, *, whole_canvas: bool) -> bool:
    width, height, left, top = (int.from_bytes(payload[i : i + 4], "big") for i in (4, 8, 12, 16))
    if payload[24] > 2 or payload[25] > 1:  # disposal and blend
        return False
    if whole_canvas:  # drawn from the picture itself
        return (width, height, left, top) == (header.width, header.height, 0, 0)
    return (
        width > 0 and height > 0 and left + width <= header.width and top + height <= header.height
    )


def _png_apart(data: bytes) -> tuple[bytes, bytes] | None:
    """For a walked animation whose picture is none of its frames: the picture
    alone, and the animation alone, its first frame become its picture. None
    for any other PNG.

    Pillow draws the first frame over that picture, where the specification
    starts from a clear canvas, so the two are decoded one by one. A first
    frame smaller than the canvas cannot be a picture, and is refused."""
    head: list[bytes] = []
    picture: list[bytes] = []
    animation: list[bytes] = []
    count = b""
    sequence = frames = 0
    for ctype, payload, whole in _png_chunks(data, _Pieces()):
        if ctype == b"acTL":
            count = whole
        elif ctype == b"IDAT":
            if frames:
                return None
            picture.append(whole)
        elif ctype == b"fcTL":
            frames += 1
            if frames == 1 and picture:
                header = _png_header(data[16:29])
                if not _png_frame_fits(payload, header, whole_canvas=True):
                    raise _Malformed
            animation.append(_png_chunk(ctype, struct.pack(">I", sequence) + payload[4:]))
            sequence += 1
        elif ctype == b"fdAT":
            if frames == 1:
                animation.append(_png_chunk(b"IDAT", payload[4:]))
            else:
                animation.append(_png_chunk(ctype, struct.pack(">I", sequence) + payload[4:]))
                sequence += 1
        elif ctype != b"IEND":
            head.append(whole)
    if not frames:
        return None
    end = _png_chunk(b"IEND", b"")
    start = _PNG_SIGNATURE + b"".join(head)
    return start + b"".join(picture) + end, start + count + b"".join(animation) + end


def _png_with_colour_of(source: bytes, rotated: bytes) -> bytes:
    """``rotated`` with the colour chunks of ``source``, both already walked.
    Pillow's encoder writes the profile and none of these."""
    colour = [w for c, _, w in _png_chunks(source, _Pieces()) if c in _PNG_COLOUR]
    after_header = 8 + 12 + 13
    return rotated[:after_header] + b"".join(colour) + rotated[after_header:]


def _gif_skip_subblocks(data: bytes, p: int, pieces: _Pieces) -> int:
    n = len(data)
    while True:
        pieces.one()
        if p >= n:
            raise _Malformed
        size = data[p]
        p += 1
        if size == 0:
            return p
        p += size


_GIF_LOOP_APPS = (b"NETSCAPE2.0", b"ANIMEXTS1.0")


def _gif_extension(block: bytes) -> bytes:
    """What stays of an extension: the four bytes of a graphic control (timing
    and transparency) and the loop count, in the one sub-block each is
    defined as. Dropped: comments (FE), plain text (01), every other
    application extension, XMP and the GIF ICC extension among them, and any
    sub-block added to the two that stay.

    A loop count in a sub-block of another size is refused: Firefox 153 and
    Pillow 12.2 read one of five bytes, Chrome 159 does not, and Firefox
    fails on one of two, so no form of it is seen the same by all."""
    if block[1] == 0xF9 and block[2] == 4:
        return block[:7] + b"\x00"
    if block[1] == 0xFF and block[2] == 11 and block[3:14] in _GIF_LOOP_APPS:
        if block[14:16] == b"\x03\x01":
            return block[:18] + b"\x00"
        if block[14] and block[15:16] == b"\x01":
            raise _Malformed
    return b""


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
    # Where the control of the next frame stands in ``out``: the last one
    # before the frame is the one a decoder applies, and stays in its place.
    control: int | None = None
    # Where each label's loop count stands in ``out``. A player applies the
    # last count it reads: Chrome 159 and gif2webp read the whole file,
    # Firefox 153 and Pillow 12.2 stop at the first frame, Pillow reads only
    # NETSCAPE. So each label keeps its last count before the first frame and
    # its last after it, in their places; one that another of its label
    # follows on the same side is read by none of them.
    loops: dict[bytes, int] = {}
    pieces = _Pieces()
    while True:
        pieces.one()
        if pos >= n:
            raise _Malformed
        block = data[pos]
        if block == 0x3B:  # trailer; anything after it is dropped
            out.append(b";")
            break
        if block == 0x2C:  # image descriptor, optional local colour table, LZW data
            if pos + 10 > n:
                raise _Malformed
            left, top, w, h, local = struct.unpack_from("<HHHHB", data, pos + 1)
            if w == 0 or h == 0 or left >= width or top >= height:
                raise _Malformed  # it covers no canvas, so nothing draws it
            end = pos + 10
            if local & 0x80:
                end += 3 * (2 ** ((local & 0x07) + 1))
            end = _gif_skip_subblocks(data, end + 1, pieces)
            out.append(data[pos:end])
            control = None
            if not frames:
                loops = {}
            frames += 1
        elif block == 0x21:  # extension
            if pos + 2 > n:
                raise _Malformed
            end = _gif_skip_subblocks(data, pos + 2, pieces)
            kept = _gif_extension(data[pos:end])
            if data[pos + 1] in (0xF9, 0x01) and control is not None:
                out[control] = b""  # replaced, or about plain text, which is dropped
                control = None
            if data[pos + 1] == 0xF9:
                control = len(out)
                out.append(kept)
            elif kept:
                label = kept[3:14]
                if label in loops:
                    out[loops[label]] = b""
                loops[label] = len(out)
                out.append(kept)
        else:
            raise _Malformed
        pos = end
    if control is not None:  # about no frame
        out[control] = b""
    if frames == 0 or width == 0 or height == 0:
        raise _Malformed
    return _Walked(b"".join(out), width, height, None)


def _riff_chunk(fourcc: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if len(payload) % 2 else b""
    return fourcc + struct.pack("<I", len(payload)) + payload + pad


def _riff_chunks(data: bytes, start: int, stop: int, pieces: _Pieces) -> list[tuple[bytes, bytes]]:
    chunks: list[tuple[bytes, bytes]] = []
    pos = start
    while pos < stop:
        pieces.one()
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


_VP8X_ANIMATION = 0x02
_VP8X_ALPHA = 0x10
_VP8X_ICC = 0x20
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


def _webp_alpha_is_one(payload: bytes, width: int, height: int) -> bool:
    """Whether an ``ALPH`` chunk is a transparency plane for that size: its
    reserved bits are zero, its method is known, and a plane stored raw is as
    long as the picture and no longer."""
    if not payload or payload[0] >> 6 or payload[0] & 0x03 > 1:
        return False
    return payload[0] & 0x03 == 1 or len(payload) == 1 + width * height


def _webp_picture(
    chunks: list[tuple[bytes, bytes]], *, transparent: bool
) -> tuple[bytes, int, int, bool]:
    """The one picture among ``chunks``, with its size and whether it is
    lossless: the first bitstream, and for a lossy one the transparency
    before it. A second picture, or a plane with no picture to apply to, is
    not kept: only its label says what it is. A plane the file's header denies
    is refused: libwebp's own decoder draws it and Pillow does not, so neither
    keeping it nor dropping it leaves the picture as it was seen."""
    alpha: bytes | None = None
    for fourcc, payload in chunks:
        if fourcc == b"ALPH" and alpha is None:
            alpha = payload
        elif fourcc == b"VP8L":
            width, height = _vp8l_size(payload)
            return _riff_chunk(fourcc, payload), width, height, True
        elif fourcc == b"VP8 ":
            width, height = _vp8_size(payload)
            picture = _riff_chunk(fourcc, payload)
            if alpha is not None:
                if not transparent or not _webp_alpha_is_one(alpha, width, height):
                    raise _Malformed
                picture = _riff_chunk(b"ALPH", alpha) + picture
            return picture, width, height, False
    raise _Malformed


def _walk_webp(data: bytes) -> _Walked:
    riff_end = 8 + _u32le(data, 4)
    if riff_end > len(data):
        raise _Malformed
    out: list[bytes] = []
    width = height = 0
    exif: bytes | None = None
    lossless = False
    header: bytes | None = None
    has_profile = has_animation = False
    frames = 0
    pieces = _Pieces()
    chunks = _riff_chunks(data, 12, riff_end, pieces)
    # The header says which of the two a file is, a picture or an animation,
    # and a decoder reads the chunks of that one only.
    flags = chunks[0][1][0] if chunks and chunks[0][0] == b"VP8X" and chunks[0][1] else 0
    animated = bool(flags & _VP8X_ANIMATION)
    transparent = bool(flags & _VP8X_ALPHA)
    for index, (fourcc, payload) in enumerate(chunks):
        if fourcc == b"VP8X":
            # First, once, and written last: its flags say what was kept.
            if len(payload) < 10 or index:
                raise _Malformed
            header = payload[:10]
            width, height = _u24le(payload, 4) + 1, _u24le(payload, 7) + 1
        elif fourcc == b"ANIM":
            if animated and not has_animation:
                if len(payload) < 6:
                    raise _Malformed
                out.append(_riff_chunk(fourcc, payload[:6]))
                has_animation = True
        elif fourcc == b"ANMF":
            if not animated:
                continue
            if len(payload) < 16:
                raise _Malformed
            # An animation's bitstreams live inside its frames, one in each.
            inner = _riff_chunks(payload, 16, len(payload), pieces)
            # The players draw a frame's plane without asking the header, so
            # one the header denies can be neither dropped nor believed.
            if not transparent and any(c == b"ALPH" for c, _ in inner):
                raise _Malformed
            picture, w, h, frame_lossless = _webp_picture(inner, transparent=transparent)
            if (w, h) != (_u24le(payload, 6) + 1, _u24le(payload, 9) + 1):
                raise _Malformed
            lossless = lossless or frame_lossless
            frames += 1
            out.append(_riff_chunk(fourcc, payload[:16] + picture))
        elif fourcc == b"ICCP":
            profile = _icc_profile(payload)
            if profile is not None and not has_profile:
                out.append(_riff_chunk(fourcc, profile))
                has_profile = True
        elif fourcc == b"EXIF" and exif is None:
            exif = payload
    if animated:
        if not frames:
            raise _Malformed
    else:
        picture, w, h, lossless = _webp_picture(chunks, transparent=transparent)
        if header is not None and (w, h) != (width, height):
            raise _Malformed
        width, height = w, h
        out.append(picture)
    if width == 0 or height == 0:
        raise _Malformed
    if header is not None:
        dropped = _VP8X_EXIF | _VP8X_XMP | (0 if has_profile else _VP8X_ICC)
        out.insert(0, _riff_chunk(b"VP8X", bytes([header[0] & ~dropped]) + header[1:]))
    body = b"".join(out)
    rebuilt = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
    return _Walked(rebuilt, width, height, exif, lossless, frames=max(1, frames))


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
    cannot read it would ignore it.

    Only the twelve-byte entries of the first directory are read, and the
    value stands in its entry. Pillow's reader copies what every entry points
    at, and entries may all point at the same bytes: 1 MB of EXIF with 2,000
    of them took 1.9 GB (measured on 2026-12-21)."""
    raw = exif[6:] if exif[:6] == b"Exif\x00\x00" else exif
    order = {b"II*\x00": "<", b"MM\x00*": ">"}.get(raw[:4])
    if order is None or len(raw) < 8:
        return 1
    start = struct.unpack_from(order + "I", raw, 4)[0]
    if start + 2 > len(raw):
        return 1
    count = struct.unpack_from(order + "H", raw, start)[0]
    for at in range(start + 2, min(start + 2 + 12 * count, len(raw) - 11), 12):
        tag, kind, values = struct.unpack_from(order + "HHI", raw, at)
        if tag != 0x0112:
            continue
        size = {3: "H", 4: "I"}.get(kind)  # SHORT by the specification; some writers use LONG
        if size is None or values != 1:
            return 1
        value = int(struct.unpack_from(order + size, raw, at + 8)[0])
        return value if 1 <= value <= 8 else 1
    return 1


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


# What one frame of an animation costs whatever its size, as pixels: decoding
# and encoding one takes about 0.1 ms with nothing in it, the time of some
# 3,000 pixels of a large picture (Pillow 12.2, under load). Counted as five
# times that because the time of a WebP grows faster than its frames: one of
# 4 MB in 1x1 frames took 220 s. A rotated animation may so have 3,000 frames
# at the default limit.
_FRAME_MIN_PIXELS = 16_384


def _refuse_too_many_frames(walked: _Walked, frames: int, max_pixels: int) -> None:
    if frames > 1 and frames * max(walked.width * walked.height, _FRAME_MIN_PIXELS) > max_pixels:
        raise ImageRefused(RefusalReason.TOO_MANY_PIXELS)


def _rotate(fmt: ImageFormat, walked: _Walked, orientation: int, max_pixels: int) -> bytes:
    """Decode the already-walked bytes, apply the orientation to the pixels and
    encode them again. Only what is passed explicitly reaches the encoder:
    each frame's ``info`` is emptied first, because Pillow's JPEG encoder
    copies a comment from it (measured with Pillow 12.2)."""
    from PIL import Image, JpegImagePlugin

    # Before the file is opened: a decoder reads every frame's header then.
    _refuse_too_many_frames(walked, walked.frames, max_pixels)
    method = _transpose_method(orientation)
    try:
        # An animated PNG may open with a picture for readers that do not play
        # it, which is no frame of the animation.
        apart = _png_apart(walked.data) if fmt is ImageFormat.PNG else None
        opening = []
        if apart is not None:
            with Image.open(io.BytesIO(apart[0]), formats=["PNG"]) as still:
                still.load()
                turned = still.transpose(method)
                turned.info = {
                    k: v for k, v in still.info.items() if k == "transparency" and v is not None
                }
                opening.append(turned)
        moving = walked.data if apart is None else apart[1]
        with Image.open(io.BytesIO(moving), formats=[_PIL_FORMAT[fmt]]) as im:
            if im.size != (walked.width, walked.height):
                raise _Malformed
            n_frames = int(getattr(im, "n_frames", 1))
            _refuse_too_many_frames(walked, n_frames, max_pixels)
            icc = im.info.get("icc_profile")
            loop = im.info.get("loop", 0)
            frames = []
            durations = []
            for index in range(n_frames):
                im.seek(index)
                # Pillow's WebP reader fills in the duration when it decodes
                # the frame, not when it seeks to it.
                im.load()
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
            pictures = opening + frames
            if fmt is ImageFormat.PNG and "transparency" in pictures[0].info:
                options["transparency"] = pictures[0].info["transparency"]
            if len(pictures) > 1:
                options.update(
                    save_all=True, append_images=pictures[1:], duration=durations, loop=loop
                )
                if opening:
                    options["default_image"] = True
            buffer = io.BytesIO()
            pictures[0].save(buffer, _PIL_FORMAT[fmt], **options)
    except (ImageRefused, _Malformed):
        raise
    except Exception as exc:
        raise _Malformed from exc
    encoded = buffer.getvalue()
    return _png_with_colour_of(walked.data, encoded) if fmt is ImageFormat.PNG else encoded


# --------------------------------------------------------------------------
# The one entry point
# --------------------------------------------------------------------------


# How many times the samples of the largest accepted canvas a JPEG's scans may
# write in all. libjpeg's own progressive script writes a full-resolution
# colour picture 14 times over in ten scans; one more scan over 49 megapixels
# costs 50 ms, so the limit is about 1.5 s of decoding. Without it a 0.3 MB
# file with 2,000 scans took 104 s.
_MAX_DECODE_PASSES = 24


def make_storable(data: bytes, *, max_pixels: int) -> StorableBytes:
    """The bytes to store for ``data``. Synchronous and CPU-bound on images:
    callers in the event loop use :func:`scrub`."""
    kind = detect(data)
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
    # Whether or not this module decodes it: a logo is decoded right after,
    # and every other picture by whoever opens it.
    if (walked.decode_samples or 0) > max_pixels * _MAX_DECODE_PASSES:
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
    if detect(data) is None:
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
        self._minted = mint

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks


def ensure_storable_stream(stream: object) -> StorableStream:
    if type(stream) is not StorableStream or getattr(stream, "_minted", None) is not _MINT:
        raise NotStorable(f"refusing to stream {type(stream).__name__}: use storable_stream")
    return stream


async def storable_stream(
    chunks: AsyncIterator[bytes],
    *,
    max_image_bytes: int,
    max_pixels: int,
    head_bytes: int = DETECT_BYTES,
) -> StorableStream:
    """Read the head of ``chunks`` (at least ``head_bytes``, and the whole of
    an ``ftyp`` box) to decide what it is. An image is read whole (refused
    past ``max_image_bytes``), cleaned and replayed; anything else is replayed
    as it arrives."""
    it = chunks.__aiter__()
    taken: list[bytes] = []
    size = 0
    wanted = max(head_bytes, DETECT_BYTES)
    measured = False
    while size < wanted or not measured:
        if size >= wanted:
            wanted = max(wanted, detect_length(b"".join(taken)[:DETECT_BYTES]))
            measured = True
            continue
        try:
            chunk = await it.__anext__()
        except StopAsyncIteration:
            break
        taken.append(chunk)
        size += len(chunk)
    head = b"".join(taken)
    if detect(head) is None:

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
