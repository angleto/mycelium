"""Every structure the walks keep, drop, move or rewrite, crossed with what a
reader may read apart (task 18ed24d1, seventh round).

Six rounds each fixed the cases a check found, and each next check found
their neighbours. This module is the whole list instead: for each format,
each structure ``mycelium_core.storable`` looks at, in each position, count,
length, form and encoding that a reader may treat differently. Every cell
was drawn, as uploaded and as stored, by Chrome 159, Firefox 153 and Pillow
12.2 with ``scripts/measure_image_readers.py``, and ADR-0111's inventory
records what each reader showed and what the walk decides.
``test_the_walk_decides_as_the_inventory_records`` holds the walk to that
table, one case per cell; ``test_the_inventory_lists_every_cell_once`` fails
on a cell the table lacks, a row no cell has, or a row written twice.

Seen failing on ca90e9ec, the sixth round, on 2026-12-22: the walk decided
114 of the 380 cells otherwise, and in 78 of them a reader drew the stored
file otherwise than the upload (``measure_image_readers.py --storable``),
among them every case of the sixth check.

The eighth round added the cells of what Pillow reads an orientation from
beyond the EXIF block, or fails on (``*-xmp-*``, ``png-text-*``, the
``sbyte``, ``float``, ``rational``, ``double``, ``continued``,
``label-twice`` and ``not-tiff`` encodings, ``jpeg-jfif-6``,
``jpeg-adobe-6``). Seen failing on d88f350b, 2026-12-23: 47 cells decided
otherwise, the 44 in which Pillow drew the stored file otherwise and the 3
``*-long-count-2`` it refused though every reader draws them upright.
"""

from __future__ import annotations

import io
import re
import struct
import zlib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from PIL import Image

from mycelium_core.storable import ImageRefused, detect, make_storable

MAX_PIXELS = 50_000_000
ADR = (
    Path(__file__).resolve().parents[2] / "docs/adr/0111-an-image-is-stored-without-its-metadata.md"
)


@dataclass(frozen=True)
class Cell:
    id: str
    structure: str
    variation: str
    source: bytes
    # How a reader's view of it is told apart: "effect" against ``plain``,
    # "orientation", "loop", or "draws" (whether it draws at all).
    reading: str = "draws"
    plain: bytes | None = None
    animated: bool = False


CELLS: list[Cell] = []


def cell(
    cid: str,
    structure: str,
    variation: str,
    source: bytes,
    reading: str = "draws",
    plain: bytes | None = None,
    animated: bool = False,
) -> None:
    CELLS.append(Cell(cid, structure, variation, source, reading, plain, animated))


# --- EXIF ------------------------------------------------------------------


def tiff(
    orientation: int = 6,
    kind: int = 3,
    count: int = 1,
    order: str = "<",
    entries: list[tuple[int, int, int, int]] | None = None,
    ifd_offset: int = 8,
    ifd1: int | None = None,
) -> bytes:
    """A TIFF structure whose first directory holds ``entries``, by default
    one orientation entry, and whose second directory holds ``ifd1``."""

    def entry(tag: int, k: int, c: int, value: int) -> bytes:
        if k in (3, 8):
            field = struct.pack(order + ("H" if k == 3 else "h"), value) + b"\0\0"
        elif k in (1, 6):
            field = bytes([value, 0, 0, 0])
        elif k == 11:
            field = struct.pack(order + "f", value)
        else:
            field = struct.pack(order + "I", value)
        return struct.pack(order + "HHI", tag, k, c) + field

    rows = entries if entries is not None else [(0x0112, kind, count, orientation)]
    body = struct.pack(order + "H", len(rows)) + b"".join(entry(*row) for row in rows)
    following = tail = b""
    if ifd1 is None:
        following = bytes(4)
    else:
        following = struct.pack(order + "I", ifd_offset + len(body) + 4)
        tail = struct.pack(order + "H", 1) + entry(0x0112, 3, 1, ifd1) + bytes(4)
    head = (b"II*\x00" if order == "<" else b"MM\x00*") + struct.pack(order + "I", ifd_offset)
    return head + bytes(ifd_offset - 8) + body + following + tail


def pointed(kind: int, value: bytes) -> bytes:
    """A TIFF structure with one orientation entry whose value, too long to
    stand in the entry, follows the directory."""
    entry = struct.pack("<HHII", 0x0112, kind, 1, 8 + 2 + 12 + 4)
    return b"II*\x00" + struct.pack("<IH", 8, 1) + entry + bytes(4) + value


ENCODINGS: list[tuple[str, bytes]] = [
    ("short-II", tiff(6)),
    ("short-MM", tiff(6, order=">")),
    ("long", tiff(6, kind=4)),
    ("long-count-2", tiff(6, kind=4, count=2)),
    ("sshort", tiff(6, kind=8)),
    ("byte", tiff(6, kind=1)),
    ("ascii", tiff(6, kind=2)),
    ("count-2", tiff(6, count=2)),
    ("value-9", tiff(9)),
    ("value-0", tiff(0)),
    ("two-entries-6-then-3", tiff(entries=[(0x0112, 3, 1, 6), (0x0112, 3, 1, 3)])),
    ("after-another-tag", tiff(entries=[(0x0131, 3, 1, 1), (0x0112, 3, 1, 6)])),
    ("second-directory-only", tiff(entries=[(0x0131, 3, 1, 1)], ifd1=6)),
    ("directory-at-16", tiff(6, ifd_offset=16)),
    ("orientation-1", tiff(1)),
    # Types only Pillow reads, which it applies when the value equals 6.
    ("sbyte", tiff(6, kind=6)),
    ("float", tiff(6, kind=11)),
    ("rational", pointed(5, struct.pack("<II", 6, 1))),
    ("double", pointed(12, struct.pack("<d", 6.0))),
]

# An XMP packet naming an orientation, as an editor writes it (an attribute)
# or as another does (an element). Pillow reads the first of either form
# anywhere in the packet, the browsers neither.
XMP_NAMESPACE = b"http://ns.adobe.com/xap/1.0/\0"


def xmp_packet(value: bytes = b"6", element: bool = False) -> bytes:
    rdf = b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    tiff_ns = b'xmlns:tiff="http://ns.adobe.com/tiff/1.0/"'
    if element:
        described = (
            b"<rdf:Description " + tiff_ns + b"><tiff:Orientation>" + value
            + b"</tiff:Orientation></rdf:Description>"
        )  # fmt: skip
    else:
        described = b"<rdf:Description " + tiff_ns + b' tiff:Orientation="' + value + b'"/>'
    return b'<x:xmpmeta xmlns:x="adobe:ns:meta/">' + rdf + described + b"</rdf:RDF></x:xmpmeta>"


def raw_profile(block: bytes) -> bytes:
    """An EXIF block as ImageMagick 6 and ExifTool write it in a PNG text
    chunk keyed ``Raw profile type exif``: a name, a length, then hexadecimal."""
    hexed = block.hex()
    lines = "\n".join(hexed[i : i + 72] for i in range(0, len(hexed), 72))
    return f"\nexif\n{len(block):8d}\n{lines}\n".encode()


NO_ORIENTATION = tiff(entries=[(0x0131, 3, 1, 1)])


# --- colour profiles ---------------------------------------------------------


def icc(gamma: float = 1.0, swap: bool = False) -> bytes:
    """A small RGB display profile: sRGB's primaries (red and green swapped
    when ``swap``) and a pure power curve, so that a reader applying it draws
    a grey or a red visibly apart from one that does not."""

    def s15(v: float) -> bytes:
        return struct.pack(">i", round(v * 65536))

    def xyz(x: float, y: float, z: float) -> bytes:
        return b"XYZ " + bytes(4) + s15(x) + s15(y) + s15(z)

    red, green = (0.4361, 0.2225, 0.0139), (0.3851, 0.7169, 0.0971)
    if swap:
        red, green = green, red
    curve = b"curv" + bytes(4) + struct.pack(">IH", 1, round(gamma * 256)) + bytes(2)
    text = b"inventory\x00"
    desc = b"desc" + bytes(4) + struct.pack(">I", len(text)) + text + bytes(8) + bytes(3 + 67)
    tags = [
        (b"desc", desc),
        (b"wtpt", xyz(0.9642, 1.0, 0.8249)),
        (b"rXYZ", xyz(*red)),
        (b"gXYZ", xyz(*green)),
        (b"bXYZ", xyz(0.1431, 0.0606, 0.7141)),
        (b"rTRC", curve),
        (b"gTRC", curve),
        (b"bTRC", curve),
    ]
    offset = 128 + 4 + 12 * len(tags)
    table, data = [], b""
    for sig, body in tags:
        body += bytes(-len(body) % 4)
        table.append(sig + struct.pack(">II", offset + len(data), len(body)))
        data += body
    size = offset + len(data)
    header = (
        struct.pack(">I", size)
        + bytes(4)
        + b"\x02\x10\x00\x00"
        + b"mntrRGB XYZ "
        + bytes(12)
        + b"acsp"
        + bytes(24)
        + bytes(4)
        + s15(0.9642)
        + s15(1.0)
        + s15(0.8249)
        + bytes(48)
    )
    return header + struct.pack(">I", len(tags)) + b"".join(table) + data


PROFILE = icc()
OTHER_PROFILE = icc(swap=True)


# --- PNG -------------------------------------------------------------------

SIG = b"\x89PNG\r\n\x1a\n"
GREY, COLOUR = (128, 128, 128), (200, 60, 40)


def ch(kind: bytes, payload: bytes, crc: int | None = None) -> bytes:
    check = zlib.crc32(kind + payload) if crc is None else crc
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", check)


def ihdr(colour: int = 2, depth: int = 8, width: int = 16, height: int = 8) -> bytes:
    return ch(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, colour, 0, 0, 0))


IEND = ch(b"IEND", b"")


def two_halves(colour: int) -> bytes:
    """16x8 pixels, the left half grey and the right half a colour."""
    row = {
        3: bytes([0] * 8 + [1] * 8),
        2: bytes(GREY) * 8 + bytes(COLOUR) * 8,
        6: (bytes(GREY) + b"\xff") * 8 + (bytes(COLOUR) + b"\xff") * 8,
        0: bytes([128] * 8 + [60] * 8),
        4: bytes([128, 255] * 8 + [60, 255] * 8),
    }[colour]
    return ch(b"IDAT", zlib.compress((b"\x00" + row) * 8))


PAL = ch(b"PLTE", bytes(GREY) + bytes(COLOUR))
SUGGESTED = ch(b"PLTE", bytes([10, 20, 30]))


def png(
    colour: int,
    before: bytes = b"",
    between: bytes = b"",
    after: bytes = b"",
    palette: bytes | None = None,
) -> bytes:
    """IHDR, ``before``, the palette, ``between``, the picture, ``after``."""
    plte = palette if palette is not None else (PAL if colour == 3 else b"")
    return SIG + ihdr(colour) + before + plte + between + two_halves(colour) + after + IEND


def halves_png(before: bytes = b"", after: bytes = b"") -> bytes:
    """16x8, red on the left and blue on the right: an orientation shows."""
    row = bytes([255, 0, 0]) * 8 + bytes([0, 0, 255]) * 8
    idat = ch(b"IDAT", zlib.compress((b"\x00" + row) * 8))
    return SIG + ihdr() + before + idat + after + IEND


def halves_palette(before: bytes = b"", between: bytes = b"") -> bytes:
    idat = ch(b"IDAT", zlib.compress((b"\x00" + bytes([0] * 8 + [1] * 8)) * 8))
    plte = ch(b"PLTE", bytes([255, 0, 0, 0, 0, 255]))
    return SIG + ihdr(3) + before + plte + between + idat + IEND


def iccp(
    profile: bytes = PROFILE,
    name: bytes = b"icc",
    method: int = 0,
    tail: bytes = b"",
    raw: bytes | None = None,
) -> bytes:
    stream = raw if raw is not None else zlib.compress(profile)
    return ch(b"iCCP", name + b"\0" + bytes([method]) + stream + tail)


def chrm(red: tuple[float, float], green: tuple[float, float]) -> bytes:
    points = (0.3127, 0.329, *red, *green, 0.15, 0.06)
    return ch(b"cHRM", struct.pack(">8I", *(round(v * 100000) for v in points)))


GAMMA_1, GAMMA_4 = ch(b"gAMA", struct.pack(">I", 100000)), ch(b"gAMA", struct.pack(">I", 25000))
GAMMA_22 = ch(b"gAMA", struct.pack(">I", 45455))
CHRM_WIDE, CHRM_SWAPPED = chrm((0.64, 0.33), (0.21, 0.71)), chrm((0.3, 0.6), (0.64, 0.33))
SRGB = ch(b"sRGB", b"\x00")
CICP_LINEAR, CICP_2020 = ch(b"cICP", bytes([1, 8, 0, 1])), ch(b"cICP", bytes([9, 13, 0, 1]))
MDCV = ch(
    b"mDCV", struct.pack(">6H2H2I", 35400, 14600, 8500, 39850, 6550, 2300, 15635, 16450, 10**7, 1)
)
CLLI = ch(b"cLLI", struct.pack(">2I", 10**7, 4 * 10**6))
NOT_A_PROFILE = iccp(raw=zlib.compress(b"not a profile" * 20))

# name: (one, another, one of the wrong length, what goes before both so
# that the chunk shows: an sRGB is only seen overriding a gamma)
COLOUR_CHUNKS: dict[str, tuple[bytes, bytes, bytes, bytes]] = {
    "gAMA": (GAMMA_1, GAMMA_4, ch(b"gAMA", GAMMA_1[8:-4] + b"\0"), b""),
    "sRGB": (SRGB, ch(b"sRGB", b"\x03"), ch(b"sRGB", b"\0\0"), GAMMA_1),
    "cHRM": (CHRM_WIDE, CHRM_SWAPPED, ch(b"cHRM", CHRM_WIDE[8:-4] + b"\0"), GAMMA_22),
    "iCCP": (iccp(), iccp(OTHER_PROFILE), NOT_A_PROFILE, b""),
    "cICP": (CICP_LINEAR, CICP_2020, ch(b"cICP", CICP_LINEAR[8:-4] + b"\0"), b""),
    "mDCV": (MDCV, MDCV, ch(b"mDCV", MDCV[8:-4] + b"\0"), CICP_2020),
    "cLLI": (CLLI, CLLI, ch(b"cLLI", CLLI[8:-4] + b"\0"), CICP_2020),
}
EXIF_6 = ch(b"eXIf", tiff(6))

for name, (one, another, wrong, base) in COLOUR_CHUNKS.items():
    s = f"PNG {name}"
    pal, rgb, rgba = png(3, before=base), png(2, before=base), png(6, before=base)
    pal_turned = png(3, before=base, between=EXIF_6)
    rgb_turned = png(2, before=base + EXIF_6)
    for cid, variation, source, plain in (
        ("pal-before-plte", "palette, before PLTE", png(3, before=base + one), pal),
        ("pal-after-plte", "palette, after PLTE", png(3, before=base, between=one), pal),
        ("pal-after-idat", "palette, after IDAT", png(3, before=base, after=one), pal),
        ("pal-twice", "palette, twice before PLTE", png(3, before=base + one + another), pal),
        (
            "pal-across-plte",
            "palette, before and after PLTE",
            png(3, before=base + one, between=another),
            pal,
        ),
        ("pal-wrong-length", "palette, wrong length", png(3, before=base + wrong), pal),
        ("rgb", "RGB", png(2, before=base + one), rgb),
        (
            "rgb-after-suggested",
            "RGB, after a suggested PLTE",
            png(2, before=base, palette=SUGGESTED, between=one),
            rgb,
        ),
        (
            "rgba-after-suggested",
            "RGBA, after a suggested PLTE",
            png(6, before=base, palette=SUGGESTED, between=one),
            rgba,
        ),
        (
            "rgb-before-suggested",
            "RGB, before a suggested PLTE",
            png(2, before=base + one, palette=SUGGESTED),
            rgb,
        ),
        ("rgb-after-idat", "RGB, after IDAT", png(2, before=base, after=one), rgb),
        ("rgb-twice", "RGB, twice", png(2, before=base + one + another), rgb),
        ("rgb-bad-crc", "RGB, wrong CRC", png(2, before=base + one[:-4] + bytes(4)), rgb),
        (
            "pal-turned-before-plte",
            "palette, orientation 6, before PLTE",
            png(3, before=base + one, between=EXIF_6),
            pal_turned,
        ),
        (
            "pal-turned-after-plte",
            "palette, orientation 6, after PLTE",
            png(3, before=base, between=one + EXIF_6),
            pal_turned,
        ),
        ("rgb-turned", "RGB, orientation 6", png(2, before=base + one + EXIF_6), rgb_turned),
    ):
        cell(f"png-{name}-{cid}", s, variation, source, "effect", plain)

PLAIN_RGB = png(2)
cell(
    "png-sRGB-then-iCCP",
    "PNG sRGB and iCCP",
    "sRGB then iCCP",
    png(2, before=SRGB + iccp()),
    "effect",
    PLAIN_RGB,
)
cell(
    "png-iCCP-then-sRGB",
    "PNG sRGB and iCCP",
    "iCCP then sRGB",
    png(2, before=iccp() + SRGB),
    "effect",
    PLAIN_RGB,
)
cell(
    "png-gAMA-then-iCCP",
    "PNG sRGB and iCCP",
    "gAMA then iCCP",
    png(2, before=GAMMA_1 + iccp()),
    "effect",
    PLAIN_RGB,
)
for cid, form in (
    ("name-empty", iccp(name=b"")),
    ("name-80", iccp(name=b"n" * 80)),
    ("method-1", iccp(method=1)),
    ("bytes-after-profile", iccp(raw=zlib.compress(PROFILE + b"trailing" * 10))),
    ("bytes-after-stream", iccp(tail=b"junk after the stream")),
    ("header-shorter", iccp(raw=zlib.compress(struct.pack(">I", len(PROFILE) - 40) + PROFILE[4:]))),
    ("header-longer", iccp(raw=zlib.compress(struct.pack(">I", len(PROFILE) + 40) + PROFILE[4:]))),
    ("stream-cut", iccp(raw=zlib.compress(PROFILE)[:-20])),
    ("no-acsp", iccp(raw=zlib.compress(PROFILE[:36] + b"xxxx" + PROFILE[40:]))),
    ("not-a-profile-after-idat", None),
):
    source = png(2, after=NOT_A_PROFILE) if form is None else png(2, before=form)
    cell(f"png-iCCP-{cid}", "PNG iCCP", cid.replace("-", " "), source, "effect", PLAIN_RGB)

PHYS = ch(b"pHYs", struct.pack(">IIB", 1000, 2000, 0))
SBIT = ch(b"sBIT", b"\1\1\1")
BKGD = ch(b"bKGD", struct.pack(">3H", 0, 255, 0))
for name, kept, wrong in (
    ("pHYs", PHYS, ch(b"pHYs", PHYS[8:-4] + b"\0")),
    ("sBIT", SBIT, ch(b"sBIT", b"\1\1")),
    ("bKGD", BKGD, ch(b"bKGD", b"\0\0")),
):
    s = f"PNG {name}"
    cell(f"png-{name}-rgb", s, "RGB", png(2, before=kept), "effect", PLAIN_RGB)
    cell(f"png-{name}-after-idat", s, "RGB, after IDAT", png(2, after=kept), "effect", PLAIN_RGB)
    cell(f"png-{name}-twice", s, "RGB, twice", png(2, before=kept + kept), "effect", PLAIN_RGB)
    cell(
        f"png-{name}-wrong-length",
        s,
        "RGB, wrong length",
        png(2, before=wrong),
        "effect",
        PLAIN_RGB,
    )
    cell(
        f"png-{name}-after-suggested",
        s,
        "RGB, after a suggested PLTE",
        png(2, palette=SUGGESTED, between=kept),
        "effect",
        PLAIN_RGB,
    )
cell(
    "png-gAMA-wrong-length-after-idat",
    "PNG gAMA",
    "wrong length, after IDAT",
    png(2, after=ch(b"gAMA", b"\0\1\2")),
    "effect",
    PLAIN_RGB,
)
cell(
    "png-sBIT-pal-after-plte",
    "PNG sBIT",
    "palette, after PLTE",
    png(3, between=ch(b"sBIT", b"\1\1\1")),
    "effect",
    png(3),
)
cell(
    "png-bKGD-pal-before-plte",
    "PNG bKGD",
    "palette, before PLTE",
    png(3, before=ch(b"bKGD", b"\1")),
    "effect",
    png(3),
)
clear_row = zlib.compress((b"\0" + b"\x80\x80\x80\x00" * 16) * 8)
cell(
    "png-bKGD-rgba-clear",
    "PNG bKGD",
    "RGBA, transparent pixels",
    SIG + ihdr(6) + BKGD + ch(b"IDAT", clear_row) + IEND,
)

S = "PNG PLTE"
OTHER_PAL = ch(b"PLTE", bytes(COLOUR) + bytes(GREY))
cell("png-PLTE-palette", S, "palette (control)", png(3))
cell("png-PLTE-rgb-suggested", S, "RGB, suggested", png(2, palette=SUGGESTED), "effect", PLAIN_RGB)
cell("png-PLTE-rgba-suggested", S, "RGBA, suggested", png(6, palette=SUGGESTED), "effect", png(6))
cell("png-PLTE-grey", S, "grey, forbidden", png(0, palette=SUGGESTED), "effect", png(0))
cell(
    "png-PLTE-grey-alpha",
    S,
    "grey and alpha, forbidden",
    png(4, palette=SUGGESTED),
    "effect",
    png(4),
)
cell("png-PLTE-palette-twice", S, "palette, twice", png(3, between=OTHER_PAL))
cell("png-PLTE-palette-after-idat", S, "palette, again after IDAT", png(3, after=OTHER_PAL))
cell(
    "png-PLTE-rgb-suggested-twice",
    S,
    "RGB, suggested twice",
    png(2, palette=SUGGESTED + SUGGESTED),
    "effect",
    PLAIN_RGB,
)
cell(
    "png-PLTE-rgb-suggested-after-idat",
    S,
    "RGB, suggested after IDAT",
    png(2, after=SUGGESTED),
    "effect",
    PLAIN_RGB,
)
cell(
    "png-PLTE-past-depth",
    S,
    "depth 1, three entries",
    SIG
    + ihdr(3, depth=1)
    + ch(b"PLTE", bytes(GREY) + bytes(COLOUR) + b"\1\2\3")
    + ch(b"IDAT", zlib.compress(b"\0\x00\xff" * 8))
    + IEND,
)
cell(
    "png-PLTE-length-7",
    S,
    "length 7",
    png(3, palette=ch(b"PLTE", bytes(GREY) + bytes(COLOUR) + b"\0")),
)
cell("png-PLTE-bad-crc", S, "wrong CRC", png(3, palette=PAL[:-4] + bytes(4)))
cell(
    "png-PLTE-index-past-palette",
    S,
    "a pixel names an entry past it",
    png(3, palette=ch(b"PLTE", bytes(GREY))),
)

S = "PNG tRNS"
TRNS = ch(b"tRNS", b"\xff\x00")
cell("png-tRNS-palette", S, "palette (control)", png(3, between=TRNS), "effect", png(3))
cell(
    "png-tRNS-palette-twice",
    S,
    "palette, twice",
    png(3, between=TRNS + ch(b"tRNS", b"\x00\xff")),
    "effect",
    png(3),
)
cell("png-tRNS-before-plte", S, "palette, before PLTE", png(3, before=TRNS), "effect", png(3))
cell("png-tRNS-after-idat", S, "palette, after IDAT", png(3, after=TRNS), "effect", png(3))
cell(
    "png-tRNS-longer",
    S,
    "palette, longer than PLTE",
    png(3, between=ch(b"tRNS", b"\xff\0\0")),
    "effect",
    png(3),
)
cell(
    "png-tRNS-bad-crc",
    S,
    "palette, wrong CRC",
    png(3, between=TRNS[:-4] + bytes(4)),
    "effect",
    png(3),
)
RGB_KEY = ch(b"tRNS", struct.pack(">3H", *COLOUR))
cell("png-tRNS-rgb", S, "RGB (control)", png(2, before=RGB_KEY), "effect", PLAIN_RGB)
cell(
    "png-tRNS-rgb-length-4",
    S,
    "RGB, length 4",
    png(2, before=ch(b"tRNS", struct.pack(">2H", 200, 60))),
    "effect",
    PLAIN_RGB,
)
cell(
    "png-tRNS-rgb-after-suggested",
    S,
    "RGB, after a suggested PLTE",
    png(2, palette=SUGGESTED, between=RGB_KEY),
    "effect",
    PLAIN_RGB,
)
cell("png-tRNS-rgba", S, "RGBA, forbidden", png(6, before=RGB_KEY), "effect", png(6))
cell(
    "png-tRNS-grey-alpha",
    S,
    "grey and alpha, forbidden",
    png(4, before=ch(b"tRNS", b"\0\x3c")),
    "effect",
    png(4),
)
cell("png-tRNS-grey", S, "grey (control)", png(0, before=ch(b"tRNS", b"\0\x3c")), "effect", png(0))

for kind, payload in (
    (b"tEXt", b"Comment\0hello"),
    (b"zTXt", b"Comment\0\0" + zlib.compress(b"hello")),
    (b"iTXt", b"Comment\0\0\0\0\0hello"),
    (b"tIME", b"\x07\xea\x0c\x16\0\0\0"),
    (b"sPLT", b"s\0\x08\1\2\3\4\0\1"),
    (b"oFFs", bytes(9)),
    (b"sTER", b"\0"),
    (b"dSIG", b"x" * 8),
    (b"prVt", b"private"),
):
    cell(
        f"png-drop-{kind.decode()}",
        "PNG ancillary dropped",
        kind.decode(),
        png(2, before=ch(kind, payload)),
        "effect",
        PLAIN_RGB,
    )
cell(
    "png-drop-hIST",
    "PNG ancillary dropped",
    "hIST",
    png(3, between=ch(b"hIST", b"\0\1\0\1")),
    "effect",
    png(3),
)
cell(
    "png-critical-unknown",
    "PNG critical chunks",
    "unknown critical chunk",
    png(2, before=ch(b"ABCD", b"x")),
)
picture = zlib.compress((b"\0" + bytes(GREY) * 16) * 8)
cell(
    "png-IDAT-split",
    "PNG critical chunks",
    "IDAT split in two",
    SIG + ihdr() + ch(b"IDAT", picture[:10]) + ch(b"IDAT", picture[10:]) + IEND,
)
cell(
    "png-IDAT-interrupted",
    "PNG critical chunks",
    "IDAT split by a tEXt",
    SIG
    + ihdr()
    + ch(b"IDAT", picture[:10])
    + ch(b"tEXt", b"a\0b")
    + ch(b"IDAT", picture[10:])
    + IEND,
)
cell(
    "png-IDAT-empty-after",
    "PNG critical chunks",
    "an empty IDAT after a tEXt",
    png(2, after=ch(b"tEXt", b"a\0b") + ch(b"IDAT", b"")),
)
cell("png-IHDR-twice", "PNG critical chunks", "IHDR twice", png(2, before=ihdr()))
cell(
    "png-IEND-trailer",
    "PNG critical chunks",
    "bytes after IEND",
    png(2) + b"GPS 45.1 9.2",
    "effect",
    PLAIN_RGB,
)
cell(
    "png-IEND-payload",
    "PNG critical chunks",
    "IEND with a payload",
    png(2)[:-12] + ch(b"IEND", b"x"),
)

S = "PNG eXIf orientation"
for cid, block in ENCODINGS:
    cell(
        f"png-eXIf-{cid}",
        S,
        cid.replace("-", " "),
        halves_png(before=ch(b"eXIf", block)),
        "orientation",
    )
cell("png-eXIf-after-idat", S, "after IDAT", halves_png(after=EXIF_6), "orientation")
cell(
    "png-eXIf-labelled",
    S,
    "with an Exif\\0\\0 label",
    halves_png(before=ch(b"eXIf", b"Exif\0\0" + tiff(6))),
    "orientation",
)
cell(
    "png-eXIf-twice-6-3",
    S,
    "twice, 6 then 3",
    halves_png(before=EXIF_6 + ch(b"eXIf", tiff(3))),
    "orientation",
)
cell(
    "png-eXIf-twice-1-6",
    S,
    "twice, 1 then 6",
    halves_png(before=ch(b"eXIf", tiff(1)) + EXIF_6),
    "orientation",
)
cell(
    "png-eXIf-bad-crc",
    S,
    "wrong CRC",
    halves_png(before=ch(b"eXIf", tiff(6), crc=0)),
    "orientation",
)
cell("png-eXIf-palette", S, "palette, after PLTE", halves_palette(between=EXIF_6), "orientation")
cell(
    "png-eXIf-palette-before-plte",
    S,
    "palette, before PLTE",
    halves_palette(before=EXIF_6),
    "orientation",
)
cell(
    "png-eXIf-not-tiff",
    S,
    "not a TIFF structure",
    halves_png(ch(b"eXIf", b"GPS 45.1")),
    "orientation",
)


def itxt(key: bytes, text: bytes, compressed: bool = False) -> bytes:
    body = zlib.compress(text) if compressed else text
    return ch(b"iTXt", key + b"\0" + bytes([compressed, 0]) + b"\0\0" + body)


def ztxt(key: bytes, text: bytes, method: int = 0) -> bytes:
    return ch(b"zTXt", key + b"\0" + bytes([method]) + zlib.compress(text))


XMP_KEY = b"XML:com.adobe.xmp"
RAW_KEY = b"Raw profile type exif"
S = "PNG text orientation"
for cid, variation, before, after in (
    ("xmp-itxt", "XMP in an iTXt", itxt(XMP_KEY, xmp_packet()), b""),
    ("xmp-itxt-element", "XMP element in an iTXt", itxt(XMP_KEY, xmp_packet(element=True)), b""),
    (
        "xmp-itxt-compressed",
        "XMP in a compressed iTXt",
        itxt(XMP_KEY, xmp_packet(), compressed=True),
        b"",
    ),
    ("xmp-text", "XMP in a tEXt", ch(b"tEXt", XMP_KEY + b"\0" + xmp_packet()), b""),
    ("xmp-ztxt", "XMP in a zTXt", ztxt(XMP_KEY, xmp_packet()), b""),
    ("xmp-after-idat", "XMP in an iTXt after IDAT", b"", itxt(XMP_KEY, xmp_packet())),
    (
        "xmp-beside-exif-6",
        "XMP with 1 beside an eXIf with 6",
        EXIF_6 + itxt(XMP_KEY, xmp_packet(b"1")),
        b"",
    ),
    (
        "xmp-beside-exif-without",
        "XMP with 6 beside an eXIf without orientation",
        ch(b"eXIf", NO_ORIENTATION) + itxt(XMP_KEY, xmp_packet()),
        b"",
    ),
    ("xmp-value-1", "XMP with 1", itxt(XMP_KEY, xmp_packet(b"1")), b""),
    (
        "raw-profile-text",
        "Raw profile in a tEXt",
        ch(b"tEXt", RAW_KEY + b"\0" + raw_profile(tiff(6))),
        b"",
    ),
    ("raw-profile-ztxt", "Raw profile in a zTXt", ztxt(RAW_KEY, raw_profile(tiff(6))), b""),
    ("raw-profile-itxt", "Raw profile in an iTXt", itxt(RAW_KEY, raw_profile(tiff(6))), b""),
    (
        "raw-profile-after-idat",
        "Raw profile in a tEXt after IDAT",
        b"",
        ch(b"tEXt", RAW_KEY + b"\0" + raw_profile(tiff(6))),
    ),
    (
        "raw-profile-beside-exif",
        "Raw profile with 6 beside an eXIf without orientation",
        ch(b"eXIf", NO_ORIENTATION) + ztxt(RAW_KEY, raw_profile(tiff(6))),
        b"",
    ),
    ("raw-profile-value-1", "Raw profile with 1", ztxt(RAW_KEY, raw_profile(tiff(1))), b""),
    (
        "raw-profile-not-hex",
        "Raw profile that is not hexadecimal",
        ch(b"tEXt", RAW_KEY + b"\0\nexif\n       4\nGPS!\n"),
        b"",
    ),
    ("exif-key-text", "a tEXt keyed exif", ch(b"tEXt", b"exif\0" + tiff(6)), b""),
    ("exif-key-ztxt", "a zTXt keyed exif", ztxt(b"exif", tiff(6)), b""),
    ("ztxt-method-1", "a zTXt of method 1", ztxt(b"Comment", b"GPS 45.1", method=1), b""),
    ("ztxt-over-1-mb", "a zTXt inflating past 1 MB", ztxt(b"Comment", bytes(1 << 20 | 1)), b""),
):
    cell(f"png-text-{cid}", S, variation, halves_png(before, after), "orientation")


def apng(actl: bytes | None = None, plays: int = 3, extra: bytes = b"") -> bytes:
    """Two frames, red then blue, the first the picture itself."""

    def fctl(sequence: int) -> bytes:
        return ch(b"fcTL", struct.pack(">IIIIIHHBB", sequence, 16, 8, 0, 0, 10, 100, 0, 0))

    red = zlib.compress((b"\0" + bytes([255, 0, 0]) * 16) * 8)
    blue = zlib.compress((b"\0" + bytes([0, 0, 255]) * 16) * 8)
    header = actl if actl is not None else ch(b"acTL", struct.pack(">II", 2, plays))
    return (
        SIG
        + ihdr()
        + header
        + extra
        + fctl(0)
        + ch(b"IDAT", red)
        + fctl(1)
        + ch(b"fdAT", struct.pack(">I", 2) + blue)
        + IEND
    )


S = "PNG acTL"
cell("png-acTL-control", S, "3 plays (control)", apng(), "loop", animated=True)
cell(
    "png-acTL-twice",
    S,
    "twice, 3 then 5 plays",
    apng(extra=ch(b"acTL", struct.pack(">II", 2, 5))),
    "loop",
    animated=True,
)
cell(
    "png-acTL-after-idat",
    S,
    "after IDAT",
    SIG + ihdr() + ch(b"IDAT", picture) + ch(b"acTL", struct.pack(">II", 1, 0)) + IEND,
    "loop",
    animated=True,
)
cell("png-acTL-no-frames", S, "0 frames", apng(ch(b"acTL", bytes(8))), "loop", animated=True)
cell(
    "png-acTL-fewer",
    S,
    "1 frame declared of 2",
    apng(ch(b"acTL", struct.pack(">II", 1, 0))),
    "loop",
    animated=True,
)
cell(
    "png-acTL-more",
    S,
    "3 frames declared of 2",
    apng(ch(b"acTL", struct.pack(">II", 3, 0))),
    "loop",
    animated=True,
)
cell(
    "png-acTL-length-9",
    S,
    "length 9",
    apng(ch(b"acTL", struct.pack(">II", 2, 0) + b"\0")),
    "loop",
    animated=True,
)
cell(
    "png-acTL-turned",
    S,
    "orientation 6, after acTL",
    apng(extra=EXIF_6),
    "orientation",
    animated=True,
)
cell(
    "png-acTL-turned-exif-first",
    S,
    "orientation 6, before acTL",
    SIG + ihdr() + EXIF_6 + apng()[33:],
    "orientation",
    animated=True,
)
cell(
    "png-text-raw-profile-after-second-frame",
    "PNG text orientation",
    "Raw profile after the second frame of an animation",
    apng()[:-12] + ch(b"tEXt", RAW_KEY + b"\0" + raw_profile(tiff(6))) + IEND,
    animated=True,
)


# --- GIF -------------------------------------------------------------------

NETSCAPE = b"\x21\xff\x0bNETSCAPE2.0"
LOOP_3 = NETSCAPE + b"\x03\x01\x03\x00\x00"


def gif(
    loop: bytes = LOOP_3,
    control: bytes | None = None,
    before_first: bytes = b"",
    between: bytes = b"",
    after_last: bytes = b"",
) -> bytes:
    """Two frames of 20x10, red then blue, 100 ms each."""
    frames = [Image.new("RGB", (20, 10), c) for c in ((255, 0, 0), (0, 0, 255))]
    buffer = io.BytesIO()
    frames[0].save(buffer, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    data = buffer.getvalue()
    at = data.index(NETSCAPE)
    data = data[:at] + loop + data[at + 19 :]
    first = data.index(b"\x21\xf9\x04")
    if control is not None:
        data = data[:first] + control + data[first + 8 :]
    data = data[:first] + before_first + data[first:]
    skip = first + len(before_first) + (len(control) if control is not None else 8)
    second = data.index(b"\x21\xf9\x04", skip)
    data = data[:second] + between + data[second:]
    return data[:-1] + after_last + data[-1:]


with Image.open(io.BytesIO(gif())) as _first:
    RED_INDEX = int(_first.getpixel((0, 0)))  # type: ignore[arg-type]


def gce(delay: int = 50, flags: int = 0x01, size: int = 4, extra: bytes = b"") -> bytes:
    """A graphic control: 500 ms and the first frame's colour transparent."""
    body = (struct.pack("<BHB", flags, delay, RED_INDEX) + bytes(8))[:size]
    return b"\x21\xf9" + bytes([size]) + body + extra + b"\0"


PLAIN_TEXT = b"\x21\x01\x0c" + bytes(12) + b"\x02hi\x00"
XMP_APP = b"\x21\xff\x0bXMP DataXMP\x05<x/>\x00\x00"
S = "GIF loop block"
for cid, variation, block in (
    ("control", "03 01, count 3 (control)", LOOP_3),
    ("absent", "none", b""),
    ("two-sub-blocks", "two loop sub-blocks, 0 then 3", NETSCAPE + b"\x03\x01\0\0\x03\x01\x03\0\0"),
    ("id-9", "sub-block id 9", NETSCAPE + b"\x03\x09\x03\0\0"),
    ("buffering-only", "a buffering sub-block only", NETSCAPE + b"\x05\x02\0\0\0\0\0"),
    ("buffering-then-loop", "buffering, then loop", NETSCAPE + b"\x05\x02\0\0\0\0\x03\x01\x03\0\0"),
    ("loop-then-buffering", "loop, then buffering", NETSCAPE + b"\x03\x01\x03\0\x05\x02\0\0\0\0\0"),
    ("size-5", "loop sub-block of 5 bytes", NETSCAPE + b"\x05\x01\x03\0\0\0\0"),
    ("size-2", "loop sub-block of 2 bytes", NETSCAPE + b"\x02\x01\x03\0"),
    ("size-1", "loop sub-block of 1 byte", NETSCAPE + b"\x01\x01\0"),
    ("no-sub-block", "no sub-block", NETSCAPE + b"\0"),
    ("label-12", "label of 12 bytes, NETSCAPE2.0X", b"\x21\xff\x0cNETSCAPE2.0X\x03\x01\x03\0\0"),
    ("label-10", "label of 10 bytes, NETSCAPE2.", b"\x21\xff\x0aNETSCAPE2.\x03\x01\x03\0\0"),
    ("netscape-2-1", "label NETSCAPE2.1", b"\x21\xff\x0bNETSCAPE2.1\x03\x01\x03\0\0"),
    ("lower-case", "label netscape2.0", b"\x21\xff\x0bnetscape2.0\x03\x01\x03\0\0"),
    ("animexts", "label ANIMEXTS1.0", b"\x21\xff\x0bANIMEXTS1.0\x03\x01\x03\0\0"),
    ("twice", "twice before the first frame, 3 then 5", LOOP_3 + NETSCAPE + b"\x03\x01\x05\0\0"),
    ("after-xmp", "after an XMP block", XMP_APP + LOOP_3),
):
    cell(f"gif-loop-{cid}", S, variation, gif(block), "loop", animated=True)
cell(
    "gif-loop-after-first-frame",
    S,
    "after the first frame",
    gif(b"", between=LOOP_3),
    "loop",
    animated=True,
)
cell(
    "gif-loop-before-and-after",
    S,
    "3 before and 5 after the first frame",
    gif(LOOP_3, between=NETSCAPE + b"\x03\x01\x05\0\0"),
    "loop",
    animated=True,
)

S = "GIF graphic control"
PLAIN_GIF = gif()
for cid, variation, control in (
    ("control", "4 bytes, 500 ms, transparent (control)", gce()),
    ("size-5", "5 bytes", gce(size=5)),
    ("size-3", "3 bytes", gce(size=3)),
    ("size-6", "6 bytes", gce(size=6)),
    ("size-0", "0 bytes", b"\x21\xf9\x00"),
    ("extra-sub-block", "4 bytes and another sub-block", gce(extra=b"\x02ab")),
    ("twice", "twice, the second opaque for 1 s", gce() + gce(delay=100, flags=0)),
    ("twice-reversed", "twice, the first opaque for 1 s", gce(delay=100, flags=0) + gce()),
    ("then-comment", "a comment between it and the frame", gce() + b"\x21\xfe\x02hi\x00"),
    ("then-application", "an application block between it and the frame", gce() + XMP_APP),
    ("then-plain-text", "a plain text block between it and the frame", gce() + PLAIN_TEXT),
    (
        "then-plain-text-then-another",
        "plain text, then a second control",
        gce() + PLAIN_TEXT + gce(delay=100, flags=0),
    ),
    ("flag-off", "transparency flag off, index set", gce(flags=0)),
    ("disposal-7", "disposal 7, reserved", gce(flags=0x1D)),
):
    cell(f"gif-control-{cid}", S, variation, gif(control=control), "effect", PLAIN_GIF, True)
cell(
    "gif-control-after-last-frame",
    S,
    "after the last frame",
    gif(after_last=gce()),
    "effect",
    PLAIN_GIF,
    True,
)

S = "GIF other blocks"
cell(
    "gif-comment",
    S,
    "comment",
    gif(before_first=b"\x21\xfe\x05hello\x00"),
    "effect",
    PLAIN_GIF,
    True,
)
cell("gif-plain-text", S, "plain text", gif(before_first=PLAIN_TEXT), "effect", PLAIN_GIF, True)
cell(
    "gif-extension-02",
    S,
    "extension label 02",
    gif(before_first=b"\x21\x02\x02hi\x00"),
    "effect",
    PLAIN_GIF,
    True,
)
cell("gif-xmp", S, "XMP block", gif(before_first=XMP_APP), "effect", PLAIN_GIF, True)
cell(
    "gif-xmp-orientation",
    S,
    "XMP block naming orientation 6",
    gif(
        before_first=b"\x21\xff\x0bXMP DataXMP" + bytes([len(xmp_packet())]) + xmp_packet() + b"\0"
    ),
    "effect",
    PLAIN_GIF,
    True,
)
cell(
    "gif-trailer-bytes",
    S,
    "bytes after the trailer",
    gif() + b"GPS 45.1 9.2",
    "effect",
    PLAIN_GIF,
    True,
)
cell("gif-no-trailer", S, "no trailer", gif()[:-1], "effect", PLAIN_GIF, True)


def gif_frame_at(left: int, top: int) -> bytes:
    data = gif()
    at = data.index(b"\x2c", data.index(b"\x21\xf9\x04"))
    return data[: at + 1] + struct.pack("<HH", left, top) + data[at + 5 :]


cell(
    "gif-frame-partly-outside",
    S,
    "first frame partly outside the canvas",
    gif_frame_at(10, 5),
    "effect",
    PLAIN_GIF,
    True,
)
cell(
    "gif-frame-outside",
    S,
    "first frame outside the canvas",
    gif_frame_at(30, 0),
    "effect",
    PLAIN_GIF,
    True,
)


# --- JPEG ------------------------------------------------------------------


def halves() -> Image.Image:
    im = Image.new("RGB", (16, 8), (255, 0, 0))
    im.paste((0, 0, 255), (8, 0, 16, 8))
    return im


def encoded(im: Image.Image | None = None, progressive: bool = False) -> bytes:
    buffer = io.BytesIO()
    (im or halves()).save(buffer, "JPEG", quality=95, progressive=progressive)
    return buffer.getvalue()


def seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def without_jfif(data: bytes) -> bytes:
    return data[:2] + data[4 + struct.unpack(">H", data[4:6])[0] :]


def after_marker(data: bytes, marker: int, segment: bytes) -> bytes:
    at = data.index(bytes([0xFF, marker]))
    end = at + 2 + struct.unpack(">H", data[at + 2 : at + 4])[0]
    return data[:end] + segment + data[end:]


def before_second_scan(data: bytes, segment: bytes) -> bytes:
    at = data.index(b"\xff\xda", data.index(b"\xff\xda") + 2)
    return data[:at] + segment + data[at:]


def jpeg(segments: bytes = b"", base: bytes | None = None, jfif: bool = True) -> bytes:
    data = base if base is not None else encoded()
    data = data if jfif else without_jfif(data)
    return data[:2] + segments + data[2:]


def app1(payload: bytes) -> bytes:
    return seg(0xE1, payload)


def rgb_named(data: bytes) -> bytes:
    """Components 1, 2 and 3 renamed R, G and B in the frame and every scan:
    without a JFIF or an Adobe segment, libjpeg then decodes them as RGB."""
    out = bytearray(data)
    at = data.index(b"\xff\xc0")
    for k in range(out[at + 9]):
        out[at + 10 + 3 * k] = b"RGB"[k]
    at = data.find(b"\xff\xda")
    while at >= 0:
        for k in range(out[at + 4]):
            out[at + 5 + 2 * k] = b"RGB"[out[at + 5 + 2 * k] - 1]
        at = data.find(b"\xff\xda", at + 2)
    return bytes(out)


XMP = app1(b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta/>")
S = "JPEG Exif orientation"
for cid, block in ENCODINGS:
    cell(
        f"jpeg-exif-{cid}", S, cid.replace("-", " "), jpeg(app1(b"Exif\0\0" + block)), "orientation"
    )
for cid, variation, segments in (
    ("label-00ff", "label Exif\\0\\xff", app1(b"Exif\0\xff" + tiff(6))),
    ("label-0058", "label Exif\\0X", app1(b"Exif\0X" + tiff(6))),
    ("label-lower-case", "label exif\\0\\0", app1(b"exif\0\0" + tiff(6))),
    ("no-label", "no label", app1(tiff(6))),
    ("after-xmp", "after an XMP APP1", XMP + app1(b"Exif\0\0" + tiff(6))),
    ("before-xmp", "before an XMP APP1", app1(b"Exif\0\0" + tiff(6)) + XMP),
    (
        "twice-6-3",
        "two Exif APP1, 6 then 3",
        app1(b"Exif\0\0" + tiff(6)) + app1(b"Exif\0\0" + tiff(3)),
    ),
    (
        "twice-1-6",
        "two Exif APP1, 1 then 6",
        app1(b"Exif\0\0" + tiff(1)) + app1(b"Exif\0\0" + tiff(6)),
    ),
    (
        "00ff-then-0000",
        "Exif\\0\\xff with 3, then Exif\\0\\0 with 6",
        app1(b"Exif\0\xff" + tiff(3)) + app1(b"Exif\0\0" + tiff(6)),
    ),
    (
        "directory-count-past-segment",
        "a directory counting more entries than the segment holds",
        app1(
            b"Exif\0\0II*\x00\x08\0\0\0\xf4\x01"
            + struct.pack("<HHI", 0x0112, 3, 1)
            + b"\6\0\0\0"
            + bytes(4)
        ),
    ),
):
    cell(f"jpeg-exif-{cid}", S, variation, jpeg(segments), "orientation")
cell(
    "jpeg-exif-after-sof",
    S,
    "after SOF",
    after_marker(encoded(), 0xC0, app1(b"Exif\0\0" + tiff(6))),
    "orientation",
)
cell(
    "jpeg-exif-after-jfif",
    S,
    "after JFIF",
    after_marker(encoded(), 0xE0, app1(b"Exif\0\0" + tiff(6))),
    "orientation",
)
cell(
    "jpeg-exif-between-scans",
    S,
    "between the scans of a progressive picture",
    before_second_scan(encoded(progressive=True), app1(b"Exif\0\0" + tiff(6))),
    "orientation",
)


def with_density() -> bytes:
    """The halves, encoded with a JFIF that gives a density of 72 dpi."""
    buffer = io.BytesIO()
    halves().save(buffer, "JPEG", quality=95, dpi=(72, 72))
    return buffer.getvalue()


# A first directory counting two entries, one of them in the next segment.
_CONTINUED = app1(
    b"Exif\0\0II*\x00\x08\0\0\0\x02\x00" + struct.pack("<HHI", 0x0131, 3, 1) + b"\1\0\0\0"
) + app1(b"Exif\0\0" + struct.pack("<HHI", 0x0112, 3, 1) + b"\6\0\0\0" + bytes(4))
for cid, variation, segments, base in (
    ("continued", "a directory running on into the next Exif APP1", _CONTINUED, None),
    ("label-twice", "label Exif\\0\\0 twice", app1(b"Exif\0\0Exif\0\0" + tiff(6)), None),
    ("not-tiff", "not a TIFF structure", app1(b"Exif\0\0GPS 45.1"), None),
    (
        "not-tiff-with-density",
        "not a TIFF structure, beside a JFIF with a density",
        app1(b"Exif\0\0GPS 45.1"),
        with_density(),
    ),
):
    cell(f"jpeg-exif-{cid}", S, variation, jpeg(segments, base), "orientation")

S = "JPEG XMP orientation"
for cid, variation, segments in (
    ("attribute", "an attribute", app1(XMP_NAMESPACE + xmp_packet())),
    ("element", "an element", app1(XMP_NAMESPACE + xmp_packet(element=True))),
    (
        "after-exif-without",
        "after an Exif APP1 without orientation",
        app1(b"Exif\0\0" + NO_ORIENTATION) + app1(XMP_NAMESPACE + xmp_packet()),
    ),
    (
        "beside-exif-unknown-type",
        "beside an Exif orientation entry of type 0",
        app1(b"Exif\0\0" + tiff(6, kind=0)) + app1(XMP_NAMESPACE + xmp_packet()),
    ),
    (
        "beside-exif-1",
        "with 6 beside an Exif APP1 with 1",
        app1(b"Exif\0\0" + tiff(1)) + app1(XMP_NAMESPACE + xmp_packet()),
    ),
    (
        "beside-exif-6",
        "with 3 beside an Exif APP1 with 6",
        app1(b"Exif\0\0" + tiff(6)) + app1(XMP_NAMESPACE + xmp_packet(b"3")),
    ),
    (
        "beside-exif-not-tiff",
        "beside an Exif APP1 that is not a TIFF structure",
        app1(b"Exif\0\0GPS 45.1") + app1(XMP_NAMESPACE + xmp_packet()),
    ),
    (
        "twice-1-6",
        "twice, 1 then 6",
        app1(XMP_NAMESPACE + xmp_packet(b"1")) + app1(XMP_NAMESPACE + xmp_packet()),
    ),
    (
        "twice-6-1",
        "twice, 6 then 1",
        app1(XMP_NAMESPACE + xmp_packet()) + app1(XMP_NAMESPACE + xmp_packet(b"1")),
    ),
    ("value-9", "value 9", app1(XMP_NAMESPACE + xmp_packet(b"9"))),
    (
        "in-a-comment",
        "named in an XML comment",
        app1(XMP_NAMESPACE + b"<!-- tiff:Orientation>6 -->"),
    ),
    (
        "extended",
        "in an extended XMP APP1",
        app1(b"http://ns.adobe.com/xmp/extension/\0" + xmp_packet()),
    ),
):
    cell(f"jpeg-xmp-{cid}", S, variation, jpeg(segments), "orientation")
cell(
    "jpeg-xmp-between-scans",
    S,
    "between the scans of a progressive picture",
    before_second_scan(encoded(progressive=True), app1(XMP_NAMESPACE + xmp_packet())),
    "orientation",
)

S = "JPEG JFIF"
REDDISH = encoded(Image.new("RGB", (16, 8), COLOUR))
JFIF = b"JFIF\0\1\1\0\0\1\0\1\0\0"
PLAIN_JPEG = REDDISH
# The JFIF cells say whether a JFIF makes libjpeg read R, G and B as YCbCr.
RGB_READ = rgb_named(without_jfif(REDDISH))
cell(
    "jpeg-jfif-rgb-named",
    S,
    "components named R, G, B, a JFIF (control)",
    rgb_named(REDDISH),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-rgb-named-none",
    S,
    "components named R, G, B, no JFIF",
    rgb_named(without_jfif(REDDISH)),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-rgb-named-thumbnail",
    S,
    "components named R, G, B, a JFIF with a thumbnail",
    rgb_named(jpeg(seg(0xE0, JFIF[:12] + b"\1\1\xff\0\0"), REDDISH, jfif=False)),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-rgb-named-13",
    S,
    "components named R, G, B, a JFIF of 13 bytes",
    rgb_named(jpeg(seg(0xE0, JFIF[:13]), REDDISH, jfif=False)),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-rgb-named-jfxx",
    S,
    "components named R, G, B, a JFXX only",
    rgb_named(jpeg(seg(0xE0, b"JFXX\0\x10" + bytes(8)), REDDISH, jfif=False)),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-rgb-named-version-9",
    S,
    "components named R, G, B, a JFIF of version 9.9",
    rgb_named(jpeg(seg(0xE0, b"JFIF\0\x09\x09" + JFIF[7:]), REDDISH, jfif=False)),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-rgb-named-after-sof",
    S,
    "components named R, G, B, a JFIF after SOF",
    rgb_named(after_marker(without_jfif(REDDISH), 0xC0, seg(0xE0, JFIF))),
    "effect",
    RGB_READ,
)
cell(
    "jpeg-jfif-twice",
    S,
    "twice",
    jpeg(seg(0xE0, JFIF[:9] + b"\2\0\2\0\0"), REDDISH),
    "effect",
    PLAIN_JPEG,
)
cell(
    "jpeg-jfif-longer",
    S,
    "bytes after its fourteen",
    jpeg(seg(0xE0, JFIF + b"tail"), REDDISH, jfif=False),
    "effect",
    PLAIN_JPEG,
)
cell("jpeg-jfif-6", S, "a JFIF of 6 bytes", jpeg(seg(0xE0, JFIF[:6]), REDDISH, jfif=False))


def adobe(transform: int, length: int = 12, extra: bytes = b"") -> bytes:
    return seg(0xEE, (b"Adobe\0\x64\0\0\0\0" + bytes([transform]) + extra)[:length])


S = "JPEG Adobe"
NO_JFIF = without_jfif(REDDISH)
cell("jpeg-adobe-0", S, "transform 0 on YCbCr data", jpeg(adobe(0), NO_JFIF), "effect", PLAIN_JPEG)
cell("jpeg-adobe-1", S, "transform 1 (control)", jpeg(adobe(1), NO_JFIF), "effect", PLAIN_JPEG)
cell("jpeg-adobe-11", S, "transform 0, 11 bytes", jpeg(adobe(0, 11), NO_JFIF), "effect", PLAIN_JPEG)
cell("jpeg-adobe-6", S, "6 bytes", jpeg(adobe(0, 6), NO_JFIF))
cell(
    "jpeg-adobe-14",
    S,
    "transform 0, 14 bytes",
    jpeg(adobe(0, 14, b"xy"), NO_JFIF),
    "effect",
    PLAIN_JPEG,
)
cell(
    "jpeg-adobe-twice-1-0",
    S,
    "twice, 1 then 0",
    jpeg(adobe(1) + adobe(0), NO_JFIF),
    "effect",
    PLAIN_JPEG,
)
cell(
    "jpeg-adobe-twice-0-1",
    S,
    "twice, 0 then 1",
    jpeg(adobe(0) + adobe(1), NO_JFIF),
    "effect",
    PLAIN_JPEG,
)
cell(
    "jpeg-adobe-after-sof",
    S,
    "transform 0, after SOF",
    after_marker(NO_JFIF, 0xC0, adobe(0)),
    "effect",
    PLAIN_JPEG,
)
cell(
    "jpeg-adobe-between-scans",
    S,
    "transform 0, between progressive scans",
    before_second_scan(without_jfif(encoded(Image.new("RGB", (16, 8), COLOUR), True)), adobe(0)),
    "effect",
    PLAIN_JPEG,
)
cell(
    "jpeg-adobe-with-jfif",
    S,
    "transform 0 beside a JFIF",
    jpeg(adobe(0), REDDISH),
    "effect",
    PLAIN_JPEG,
)


def icc_segments(
    profile: bytes = PROFILE,
    parts: int = 1,
    order: list[int] | None = None,
    numbers: list[int] | None = None,
    count: int | None = None,
) -> bytes:
    size = -(-len(profile) // parts)
    pieces = [profile[i : i + size] for i in range(0, len(profile), size)]
    total = count or len(pieces)
    marks = numbers or list(range(1, len(pieces) + 1))
    segments = [
        seg(0xE2, b"ICC_PROFILE\0" + bytes([marks[k], total]) + piece)
        for k, piece in enumerate(pieces)
    ]
    return b"".join(segments[k] for k in (order or range(len(segments))))


S = "JPEG ICC"
GREY_JPEG = encoded(Image.new("RGB", (16, 8), GREY))
for cid, variation, segments in (
    ("one", "one segment (control)", icc_segments()),
    ("two", "two segments in order", icc_segments(parts=2)),
    ("two-reversed", "two segments, 2 then 1", icc_segments(parts=2, order=[1, 0])),
    ("three-shuffled", "three segments, 3, 1, 2", icc_segments(parts=3, order=[2, 0, 1])),
    ("numbered-1-twice", "two segments both numbered 1", icc_segments(parts=2, numbers=[1, 1])),
    ("one-of-two", "one segment that says 1 of 2", icc_segments(count=2)),
    ("numbered-0", "one segment numbered 0", icc_segments(numbers=[0])),
    (
        "bytes-after",
        "bytes after the profile",
        seg(0xE2, b"ICC_PROFILE\0\1\1" + PROFILE + b"trailing"),
    ),
    (
        "no-acsp",
        "no acsp signature",
        seg(0xE2, b"ICC_PROFILE\0\1\1" + PROFILE[:36] + b"xxxx" + PROFILE[40:]),
    ),
    ("two-profiles", "two profiles, each 1 of 1", icc_segments() + icc_segments(OTHER_PROFILE)),
    (
        "header-shorter",
        "a header size short of the data",
        seg(0xE2, b"ICC_PROFILE\0\1\1" + struct.pack(">I", len(PROFILE) - 40) + PROFILE[4:]),
    ),
    (
        "label-only",
        "a label with no number, then a profile",
        seg(0xE2, b"ICC_PROFILE\0\1") + icc_segments(),
    ),
):
    cell(f"jpeg-icc-{cid}", S, variation, jpeg(segments, GREY_JPEG), "effect", GREY_JPEG)
cell(
    "jpeg-icc-after-sof",
    S,
    "after SOF",
    after_marker(GREY_JPEG, 0xC0, icc_segments()),
    "effect",
    GREY_JPEG,
)
cell(
    "jpeg-icc-between-scans",
    S,
    "between progressive scans",
    before_second_scan(encoded(Image.new("RGB", (16, 8), GREY), True), icc_segments()),
    "effect",
    GREY_JPEG,
)

S = "JPEG other segments"
cell("jpeg-com", S, "COM", jpeg(seg(0xFE, b"hello")), "effect", encoded())
cell(
    "jpeg-app13",
    S,
    "APP13 Photoshop",
    jpeg(seg(0xED, b"Photoshop 3.0\x008BIM\x04\x04" + bytes(6))),
    "effect",
    encoded(),
)
cell("jpeg-app15", S, "APP15", jpeg(seg(0xEF, b"x" * 10)), "effect", encoded())
cell(
    "jpeg-mpf",
    S,
    "APP2 MPF and a second picture after EOI",
    jpeg(seg(0xE2, b"MPF\0II*\0\x08\0\0\0\0\0")) + encoded(),
    "effect",
    encoded(),
)
cell("jpeg-trailer", S, "bytes after EOI", jpeg() + b"GPS 45.1 9.2", "effect", encoded())
cell(
    "jpeg-table-after-scan",
    S,
    "DQT after the last scan",
    (lambda d: d[:-2] + seg(0xDB, b"\0" + bytes(range(64))) + d[-2:])(encoded()),
    "effect",
    encoded(),
)
cell(
    "jpeg-table-byte-after",
    S,
    "DQT with a byte after its table",
    jpeg(seg(0xDB, b"\1" + bytes(range(1, 65)) + b"\0")),
    "effect",
    encoded(),
)
cell("jpeg-no-eoi", S, "no EOI", encoded()[:-2], "effect", encoded())


# --- WebP ------------------------------------------------------------------


def riff(chunks: list[tuple[bytes, bytes]]) -> bytes:
    body = b"".join(k + struct.pack("<I", len(p)) + p + b"\0" * (len(p) % 2) for k, p in chunks)
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def riff_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    out, at = [], 12
    while at + 8 <= len(data):
        n = struct.unpack("<I", data[at + 4 : at + 8])[0]
        out.append((data[at : at + 4], data[at + 8 : at + 8 + n]))
        at += 8 + n + (n & 1)
    return out


def bitstream(im: Image.Image, lossless: bool) -> list[tuple[bytes, bytes]]:
    buffer = io.BytesIO()
    im.save(buffer, "WEBP", lossless=lossless, quality=90, exact=True)
    return riff_chunks(buffer.getvalue())


def vp8x(flags: int, width: int = 16, height: int = 8, extra: bytes = b"") -> tuple[bytes, bytes]:
    size = (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"VP8X", bytes([flags, 0, 0, 0]) + size + extra


HALVES = bitstream(halves(), True)[-1]
HALVES_LOSSY = bitstream(halves(), False)[-1]
GREY_WEBP = bitstream(Image.new("RGB", (16, 8), GREY), True)[-1]
_clear = Image.new("RGBA", (16, 8), (255, 0, 0, 255))
_clear.paste((0, 0, 255, 0), (8, 0, 16, 8))
ALPH, VP8_ALPHA = (c for c in bitstream(_clear, False) if c[0] in (b"ALPH", b"VP8 "))
S = "WebP EXIF orientation"
for cid, block in ENCODINGS:
    cell(
        f"webp-exif-{cid}",
        S,
        cid.replace("-", " "),
        riff([vp8x(0x08), HALVES, (b"EXIF", block)]),
        "orientation",
    )
for cid, variation, chunks in (
    (
        "labelled",
        "with an Exif\\0\\0 label",
        [vp8x(0x08), HALVES, (b"EXIF", b"Exif\0\0" + tiff(6))],
    ),
    ("flag-off", "EXIF flag off", [vp8x(0x00), HALVES, (b"EXIF", tiff(6))]),
    ("before-bitstream", "before the bitstream", [vp8x(0x08), (b"EXIF", tiff(6)), HALVES]),
    (
        "lossy",
        "lossy, as cwebp -metadata exif writes it",
        [vp8x(0x08), HALVES_LOSSY, (b"EXIF", tiff(6))],
    ),
    ("twice-1-6", "twice, 1 then 6", [vp8x(0x08), HALVES, (b"EXIF", tiff(1)), (b"EXIF", tiff(6))]),
    ("not-tiff", "not a TIFF structure", [vp8x(0x08), HALVES, (b"EXIF", b"GPS 45.1")]),
):
    cell(f"webp-exif-{cid}", S, variation, riff(chunks), "orientation")

S = "WebP XMP orientation"
for cid, variation, chunks in (
    ("flagged", "XMP flag on", [vp8x(0x04), HALVES, (b"XMP ", xmp_packet())]),
    ("flag-off", "XMP flag off", [vp8x(0x00), HALVES, (b"XMP ", xmp_packet())]),
    ("before-bitstream", "before the bitstream", [vp8x(0x04), (b"XMP ", xmp_packet()), HALVES]),
    (
        "twice-1-6",
        "twice, 1 then 6",
        [vp8x(0x04), HALVES, (b"XMP ", xmp_packet(b"1")), (b"XMP ", xmp_packet())],
    ),
    (
        "beside-exif-1",
        "with 6 beside an EXIF with 1",
        [vp8x(0x0C), HALVES, (b"EXIF", tiff(1)), (b"XMP ", xmp_packet())],
    ),
    (
        "beside-exif-flag-off",
        "with 6 beside an EXIF without orientation whose flag is off",
        [vp8x(0x04), HALVES, (b"EXIF", NO_ORIENTATION), (b"XMP ", xmp_packet())],
    ),
):
    cell(f"webp-xmp-{cid}", S, variation, riff(chunks), "orientation")

S = "WebP ICCP"
PLAIN_WEBP = riff([GREY_WEBP])
for cid, variation, chunks in (
    ("control", "before the bitstream (control)", [vp8x(0x20), (b"ICCP", PROFILE), GREY_WEBP]),
    ("flag-off", "ICC flag off", [vp8x(0x00), (b"ICCP", PROFILE), GREY_WEBP]),
    ("flag-without-chunk", "ICC flag on, no ICCP", [vp8x(0x20), GREY_WEBP]),
    ("after-bitstream", "after the bitstream", [vp8x(0x20), GREY_WEBP, (b"ICCP", PROFILE)]),
    ("twice", "twice", [vp8x(0x20), (b"ICCP", PROFILE), (b"ICCP", OTHER_PROFILE), GREY_WEBP]),
    ("not-a-profile", "not a profile", [vp8x(0x20), (b"ICCP", b"x" * 200), GREY_WEBP]),
    (
        "bytes-after",
        "bytes after the profile",
        [vp8x(0x20), (b"ICCP", PROFILE + b"trailing"), GREY_WEBP],
    ),
    (
        "not-a-profile-then-profile",
        "not a profile, then a profile",
        [vp8x(0x20), (b"ICCP", b"x" * 200), (b"ICCP", PROFILE), GREY_WEBP],
    ),
):
    cell(f"webp-iccp-{cid}", S, variation, riff(chunks), "effect", PLAIN_WEBP)

S = "WebP ALPH"
PLAIN_ALPHA = riff([vp8x(0x00), VP8_ALPHA])
for cid, variation, chunks in (
    ("control", "before VP8, alpha flag on (control)", [vp8x(0x10), ALPH, VP8_ALPHA]),
    ("flag-off", "alpha flag off", [vp8x(0x00), ALPH, VP8_ALPHA]),
    ("twice", "twice", [vp8x(0x10), ALPH, (b"ALPH", b"\0" + b"\xff" * 128), VP8_ALPHA]),
    ("after-vp8", "after VP8", [vp8x(0x10), VP8_ALPHA, ALPH]),
    ("before-vp8l", "before VP8L", [vp8x(0x10), ALPH, HALVES]),
    (
        "apart",
        "an unknown chunk between it and VP8",
        [vp8x(0x10), ALPH, (b"ABCD", b"gps!"), VP8_ALPHA],
    ),
):
    cell(f"webp-alph-{cid}", S, variation, riff(chunks), "effect", PLAIN_ALPHA)

S = "WebP chunks"
PLAIN_HALVES = riff([HALVES])
for cid, variation, chunks in (
    ("simple-lossy", "simple lossy (control)", [HALVES_LOSSY]),
    ("second-bitstream", "a second VP8L", [vp8x(0x00), HALVES, GREY_WEBP]),
    ("simple-second-bitstream", "a simple file, a second VP8L", [HALVES, GREY_WEBP]),
    ("unknown", "an unknown chunk", [vp8x(0x00), (b"ABCD", b"hello"), HALVES]),
    ("xmp", "XMP", [vp8x(0x04), HALVES, (b"XMP ", b"<x/>")]),
    ("vp8x-12", "a VP8X of 12 bytes", [vp8x(0x00, extra=b"\0\0"), HALVES]),
    ("vp8x-canvas", "a VP8X canvas of 17x8", [vp8x(0x00, width=17), HALVES]),
    (
        "frame-in-picture",
        "an ANMF, animation flag off",
        [
            vp8x(0x00),
            HALVES,
            (b"ANMF", bytes(16) + b"VP8L" + struct.pack("<I", len(GREY_WEBP[1])) + GREY_WEBP[1]),
        ],
    ),
    ("anim-in-picture", "an ANIM, animation flag off", [vp8x(0x00), (b"ANIM", bytes(6)), HALVES]),
):
    cell(f"webp-{cid}", S, variation, riff(chunks), "effect", PLAIN_HALVES)
cell(
    "webp-riff-trailer",
    S,
    "bytes after the RIFF size",
    riff([HALVES]) + b"GPS 45.1 9.2",
    "effect",
    PLAIN_HALVES,
)

_buffer = io.BytesIO()
_red_blue = [Image.new("RGB", (16, 8), c) for c in ((255, 0, 0), (0, 0, 255))]
_red_blue[0].save(
    _buffer, "WEBP", save_all=True, append_images=_red_blue[1:], duration=100, loop=3, lossless=True
)
ANIMATED = riff_chunks(_buffer.getvalue())
_anim = next(i for i, (k, _) in enumerate(ANIMATED) if k == b"ANIM")
_first = next(i for i, (k, _) in enumerate(ANIMATED) if k == b"ANMF")
S = "WebP ANIM and ANMF"
for cid, variation, chunks in (
    ("control", "loop 3 (control)", ANIMATED),
    (
        "anim-twice",
        "ANIM twice, 3 then 5",
        [
            *ANIMATED[: _anim + 1],
            (b"ANIM", ANIMATED[_anim][1][:4] + b"\5\0"),
            *ANIMATED[_anim + 1 :],
        ],
    ),
    ("anim-missing", "no ANIM", ANIMATED[:_anim] + ANIMATED[_anim + 1 :]),
    (
        "anim-8",
        "an ANIM of 8 bytes",
        [*ANIMATED[:_anim], (b"ANIM", ANIMATED[_anim][1] + b"\0\0"), *ANIMATED[_anim + 1 :]],
    ),
    (
        "anim-after-frames",
        "ANIM after the frames",
        ANIMATED[:_anim] + ANIMATED[_anim + 1 :] + [ANIMATED[_anim]],
    ),
    (
        "frame-unknown-inside",
        "an unknown chunk inside a frame",
        [(k, p + b"ABCD\4\0\0\0gps!" if i == _first else p) for i, (k, p) in enumerate(ANIMATED)],
    ),
    (
        "flag-off",
        "animation flag off, frames present",
        [(b"VP8X", bytes([ANIMATED[0][1][0] & ~0x02]) + ANIMATED[0][1][1:]), *ANIMATED[1:]],
    ),
):
    cell(f"webp-anim-{cid}", S, variation, riff(chunks), "loop", animated=True)
cell(
    "webp-anim-turned",
    S,
    "orientation 6",
    riff(
        [
            (b"VP8X", bytes([ANIMATED[0][1][0] | 0x08]) + ANIMATED[0][1][1:]),
            *ANIMATED[1:],
            (b"EXIF", tiff(6)),
        ]
    ),
    "orientation",
    animated=True,
)


# --- what the walk decides, in words ------------------------------------------


def _png_items(data: bytes) -> tuple[list[tuple[str, bytes]], str]:
    items, at, size = [], 8, ""
    while at + 12 <= len(data):
        n = int.from_bytes(data[at : at + 4], "big")
        kind = data[at + 4 : at + 8]
        items.append((kind.decode("latin-1"), data[at : at + 12 + n]))
        if kind == b"IHDR":
            size = "{}x{}".format(*struct.unpack(">II", data[at + 8 : at + 16]))
        at += 12 + n
        if kind == b"IEND":
            break
    if at < len(data):
        items.append(("bytes after IEND", data[at:]))
    return items, size


_JPEG_LABELS = (
    (b"Exif", "Exif"),
    (b"JFIF", "JFIF"),
    (b"JFXX", "JFXX"),
    (b"ICC_PROFILE", "ICC"),
    (b"Adobe", "Adobe"),
    (b"http://ns.adobe.com", "XMP"),
    (b"MPF", "MPF"),
)


def _jpeg_items(data: bytes) -> tuple[list[tuple[str, bytes]], str]:
    items, at, size = [], 2, ""
    while at + 2 <= len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        if marker == 0xD9:
            items.append(("EOI", b"\xff\xd9"))
            at += 2
            break
        end = at + 2 + struct.unpack(">H", data[at + 2 : at + 4])[0]
        payload = data[at + 4 : end]
        if marker == 0xDA:
            found = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]").search(data, end)
            end = found.start() if found else len(data)
            name = "SOS"
        elif 0xE0 <= marker <= 0xEF:
            label = next((t for p, t in _JPEG_LABELS if payload.startswith(p)), "")
            name = f"APP{marker - 0xE0} {label}".strip()
        elif marker in (0xC0, 0xC1, 0xC2):
            name = "SOF"
            size = "{1}x{0}".format(*struct.unpack(">HH", payload[1:5]))
        else:
            name = {0xDB: "DQT", 0xC4: "DHT", 0xFE: "COM", 0xDD: "DRI"}.get(marker, f"{marker:02X}")
        items.append((name, data[at:end]))
        at = end
    if at < len(data):
        items.append(("bytes after EOI", data[at:]))
    return items, size


def _gif_items(data: bytes) -> tuple[list[tuple[str, bytes]], str]:
    size = "{}x{}".format(*struct.unpack("<HH", data[6:10]))
    at = 13 + (3 * 2 ** ((data[10] & 7) + 1) if data[10] & 0x80 else 0)
    items = []

    def skip(p: int) -> int:
        while p < len(data) and data[p]:
            p += data[p] + 1
        return p + 1

    while at < len(data):
        block = data[at]
        if block == 0x3B:
            items.append(("trailer", b";"))
            at += 1
            break
        if block == 0x2C:
            local = data[at + 9]
            end = at + 10 + (3 * 2 ** ((local & 7) + 1) if local & 0x80 else 0)
            end = skip(end + 1)
            name = "frame"
        elif block == 0x21:
            end = skip(at + 2)
            label = data[at + 1]
            name = {0xF9: "control", 0xFE: "comment", 0x01: "plain text"}.get(
                label, f"extension {label:02X}"
            )
            if label == 0xFF:
                name = "application " + data[at + 3 : at + 3 + data[at + 2]].decode("latin-1")
        else:
            break
        items.append((name, data[at:end]))
        at = end
    if at < len(data):
        items.append(("bytes after the trailer", data[at:]))
    return items, size


def _webp_items(data: bytes) -> tuple[list[tuple[str, bytes]], str]:
    end = 8 + struct.unpack("<I", data[4:8])[0]
    items = [(k.decode("latin-1").strip(), k + p) for k, p in riff_chunks(data[:end])]
    if end < len(data):
        items.append(("bytes after the RIFF", data[end:]))
    return items, ""


def _items(data: bytes) -> tuple[list[tuple[str, bytes]], str]:
    if data[:8] == SIG:
        return _png_items(data)
    if data[:2] == b"\xff\xd8":
        return _jpeg_items(data)
    if data[:3] == b"GIF":
        return _gif_items(data)
    return _webp_items(data)


def decision(source: bytes, stored: bytes | None) -> str:
    """What the walk did, as the inventory writes it: refuse, keep, rotate,
    or which pieces it dropped and which it rewrote."""
    if stored is None:
        return "refuse"
    if stored == source:
        return "keep"
    before, size_before = _items(source)
    after, size_after = _items(stored)
    if size_before != size_after:
        return f"rotate to {size_after}"
    kept = list(after)
    changed = []
    for item in before:
        if item in kept:
            kept.remove(item)
        else:
            changed.append(item[0])
    words: list[str] = []
    for name in changed:
        same_name = next((item for item in kept if item[0] == name), None)
        if same_name is not None:
            kept.remove(same_name)
        word = f"rewrite {name}" if same_name is not None else f"drop {name}"
        if word not in words:
            words.append(word)
    words += [f"add {name}" for name, _ in kept if f"add {name}" not in words]
    if not words:
        order = [name for name, _ in after]
        moved = [n for n, m in zip([name for name, _ in before], order, strict=True) if n != m]
        return "move " + ", ".join(dict.fromkeys(moved))
    return "; ".join(words)


def store(source: bytes, maker: Callable[..., bytes] = make_storable) -> bytes | None:
    try:
        return bytes(maker(source, max_pixels=MAX_PIXELS))
    except ImageRefused:
        return None


# --- the table in ADR-0111 -------------------------------------------------------


def inventory_rows() -> list[list[str]]:
    """The rows of the inventory, each a list of its cells' text."""
    text = ADR.read_text(encoding="utf-8")
    start = text.index("<!-- inventory:begin -->")
    end = text.index("<!-- inventory:end -->")
    rows = []
    for line in text[start:end].splitlines():
        if line.startswith("| `"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows


def counts_sentence(decisions: list[str]) -> str:
    """The sentence of ADR-0111 that counts the decisions of the table,
    written by ``measure_image_readers.py --write`` beside it."""
    kept = sum(d == "keep" for d in decisions)
    refused = sum(d == "refuse" for d in decisions)
    changed = sum(
        d.startswith(("rotate", "move")) or "rewrite" in d or "add " in d
        for d in decisions
        if d not in ("keep", "refuse")
    )
    dropped = len(decisions) - kept - refused - changed
    return (
        f"Of the {len(decisions)} cells, {kept} are kept as they came, {dropped} lose a "
        f"piece, {changed} are rewritten, moved or rotated, and {refused} are refused."
    )


def _recorded() -> dict[str, str]:
    return {row[0].strip("`"): row[-1] for row in inventory_rows()}


def test_the_inventory_lists_every_cell_once() -> None:
    listed = [row[0].strip("`") for row in inventory_rows()]
    assert len(listed) == len(set(listed)), "a row is written twice"
    built = [c.id for c in CELLS]
    assert len(built) == len(set(built)), "a cell is built twice"
    assert set(listed) == set(built)


@pytest.mark.parametrize("item", CELLS, ids=[c.id for c in CELLS])
def test_the_walk_decides_as_the_inventory_records(item: Cell) -> None:
    """The decision ADR-0111 records for the cell, which the readers'
    measurement beside it justifies, is what the walk does."""
    assert decision(item.source, store(item.source)) == _recorded()[item.id]


def test_the_counts_are_the_tables() -> None:
    text = ADR.read_text(encoding="utf-8")
    start = text.index("<!-- inventory-counts:begin -->") + len("<!-- inventory-counts:begin -->\n")
    written = " ".join(text[start : text.index("<!-- inventory-counts:end -->")].split())
    assert written == counts_sentence([row[-1] for row in inventory_rows()]), (
        "run scripts/measure_image_readers.py --write"
    )


# --- fields kept whatever their value -------------------------------------------

# Every byte the walk keeps whatever its value lies in a field ADR-0111's
# limits name, or in the picture's own data (task 18ed24d1, eighth round).
#
# The limits listed the kept fields by hand, and the seventh check found eight
# the list left out (``cHRM``, ``mDCV``, ``cLLI``, ``bKGD``, ``gAMA``, ``cICP``,
# ``sBIT``, the Adobe segment's version and flags). Here the list is measured
# instead: for each piece the walk keeps byte for byte, in the first cell of the
# inventory that keeps it, each byte is flipped and the file stored again; a
# byte stored flipped is one the walk keeps whatever its value. Each such byte
# must fall in a field ``FIELDS`` declares, under words the limits carry, or in
# a piece that is the picture itself (``PICTURE``), which the limits name as
# picture data, tables, palettes and profiles. A declared field no byte falls in
# is stale, and fails too.
#
# Seen failing on d88f350b with its ADR, 2026-12-23: the limits then named a
# ``pHYs`` and a JFIF's density only, so
# ``test_every_named_field_is_in_the_limits_and_kept`` failed on the first
# field it read, ``cHRM``; the flipped bytes of the others (the eight above,
# ``sRGB``, the ``iCCP`` name, the animation counts, delays, durations and
# sequence numbers, the GIF screen's two bytes, the WebP reserved bytes and
# ``ANIM``) were stored as they were on that walk too.

# (format, piece as the inventory names it) -> the fields of free value in
# it, as (first byte, last byte, words the limits use for it), offsets from
# the start of the piece, its header included.
FIELDS: dict[tuple[str, str], list[tuple[int, int, str]]] = {
    ("PNG", "cHRM"): [(8, 39, "`cHRM` 32 bytes")],
    ("PNG", "mDCV"): [(8, 31, "`mDCV` 24")],
    ("PNG", "pHYs"): [(8, 16, "`pHYs` 9")],
    ("PNG", "cLLI"): [(8, 15, "`cLLI` 8")],
    ("PNG", "bKGD"): [(8, 13, "`bKGD` up to 6")],
    ("PNG", "gAMA"): [(8, 11, "`gAMA` 4")],
    ("PNG", "cICP"): [(8, 11, "`cICP` 4")],
    ("PNG", "sBIT"): [(8, 11, "`sBIT` up to 4")],
    ("PNG", "sRGB"): [(8, 8, "`sRGB` 1")],
    ("PNG", "iCCP"): [(8, 86, "the name of an `iCCP`")],
    ("PNG", "acTL"): [(12, 15, "the play count of `acTL`")],
    ("PNG", "fcTL"): [(8, 11, "sequence number of its `fcTL`"), (28, 31, "its delay")],
    ("PNG", "fdAT"): [(8, 11, "of each of its `fdAT`")],
    ("JPEG", "APP0 JFIF"): [(9, 15, "a JFIF's version, unit and density")],
    ("JPEG", "APP14 Adobe"): [(9, 15, "Adobe segment's version and flags")],
    ("GIF", "screen"): [(11, 12, "background index and pixel aspect ratio")],
    ("GIF", "control"): [(3, 6, "in each frame's control its delay")],
    ("GIF", "application NETSCAPE2.0"): [(16, 17, "a loop count")],
    ("GIF", "application ANIMEXTS1.0"): [(16, 17, "a loop count")],
    ("WebP", "VP8X"): [(9, 11, "reserved bytes of `VP8X`")],
    ("WebP", "ANIM"): [(8, 13, "loop count of `ANIM`")],
    ("WebP", "ANMF"): [(20, 23, "in each frame its duration")],
}

# Pieces that are the picture, or the part of one a range below names: its
# geometry, its coded data, its tables, palette, transparency and profile.
PICTURE: dict[tuple[str, str], list[tuple[int, int]] | None] = {
    ("PNG", "IHDR"): None,
    ("PNG", "PLTE"): None,
    ("PNG", "tRNS"): None,
    ("PNG", "IDAT"): None,
    ("PNG", "fdAT"): [(12, 1 << 30)],
    ("PNG", "iCCP"): [(87, 1 << 30)],
    ("JPEG", "APP2 ICC"): None,
    ("JPEG", "DQT"): None,
    ("JPEG", "DHT"): None,
    ("JPEG", "SOF"): None,
    ("JPEG", "SOS"): None,
    ("JPEG", "DRI"): None,
    ("GIF", "screen"): [(6, 9)],  # its size
    ("GIF", "frame"): None,
    ("WebP", "ALPH"): None,
    ("WebP", "VP8 "): None,
    ("WebP", "VP8L"): None,
    ("WebP", "ICCP"): None,
    ("WebP", "ANMF"): [(8, 19), (24, 1 << 30)],  # its place and size, its picture
}

_FORMATS = {b"\x89P": "PNG", b"\xff\xd8": "JPEG", b"GI": "GIF", b"RI": "WebP"}


def _pieces(source: bytes) -> list[tuple[str, int, bytes]]:
    """(name, offset, bytes) of each piece of ``source``, chunk headers
    included."""
    if source[:2] == b"RI":
        out, at = [], 12
        while at + 8 <= len(source):
            n = int.from_bytes(source[at + 4 : at + 8], "little")
            out.append((source[at : at + 4].decode("latin-1"), at, source[at : at + 8 + n]))
            at += 8 + n + (n & 1)
        return out
    out, cursor = [], 0
    items = _items(source)[0]
    if source[:2] == b"GI":
        items = [("screen", source[:13]), *items]
    for name, raw in items:
        at = source.find(raw, cursor)
        if at >= 0:
            out.append((name, at, raw))
            cursor = at + len(raw)
    return out


def _flipped(source: bytes, fmt: str, at: int, raw: bytes, k: int) -> bytes | None:
    mutated = bytearray(source)
    mutated[at + k] ^= 0x5A
    if fmt == "PNG":
        if not 8 <= k < len(raw) - 4:
            return None  # its length, type or checksum: no field
        body = bytes(mutated[at + 4 : at + len(raw) - 4])
        mutated[at + len(raw) - 4 : at + len(raw)] = zlib.crc32(body).to_bytes(4, "big")
    return bytes(mutated)


def _free_bytes() -> dict[tuple[str, str], set[int]]:
    found: dict[tuple[str, str], set[int]] = defaultdict(set)
    measured: set[tuple[str, str]] = set()
    for item in CELLS:
        stored = store(item.source)
        if stored is None or _items(stored)[1] != _items(item.source)[1]:
            continue  # refused, or turned: the encoder wrote what stays
        fmt = _FORMATS[item.source[:2]]
        for name, at, raw in _pieces(item.source):
            key = (fmt, name)
            if key in measured or raw not in stored:
                continue
            measured.add(key)
            for k in range(len(raw)):
                mutated = _flipped(item.source, fmt, at, raw, k)
                if mutated is None or detect(mutated[:64]) != detect(item.source[:64]):
                    continue  # no field, or no longer an image (a limit of its own)
                again = store(mutated)
                if again is not None and mutated[at : at + len(raw)] in again:
                    found[key].add(k)
    return found


def _free_limits() -> str:
    text = ADR.read_text(encoding="utf-8")
    start = text.index("What this does not protect against")
    return text[start : text.index("## Alternatives rejected")]


@pytest.fixture(scope="module")
def free() -> dict[tuple[str, str], set[int]]:
    return _free_bytes()


def test_every_byte_kept_whatever_its_value_is_in_a_named_field(
    free: dict[tuple[str, str], set[int]],
) -> None:
    unnamed = {}
    for key, offsets in free.items():
        if key in PICTURE and PICTURE[key] is None:
            continue
        ranges = [(a, b) for a, b, _ in FIELDS.get(key, [])] + (PICTURE.get(key) or [])
        left = sorted(k for k in offsets if not any(a <= k <= b for a, b in ranges))
        if left:
            unnamed[key] = left
    assert not unnamed, f"bytes kept whatever their value, in no named field: {unnamed}"


def test_every_named_field_is_in_the_limits_and_kept(
    free: dict[tuple[str, str], set[int]],
) -> None:
    limits = " ".join(_free_limits().split())
    for key, fields in FIELDS.items():
        for first, last, words in fields:
            assert " ".join(words.split()) in limits, f"{key} {words!r} is not in the limits"
            assert any(first <= k <= last for k in free.get(key, ())), f"{key} {words!r} is stale"
