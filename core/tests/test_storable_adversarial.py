"""Adversarial verification of ``mycelium_core.storable`` (task 18ed24d1).

Written by a verifier that did not write the module. Each hostile image is
built here by hand (bytes, not Pillow's metadata writers), and what comes out
is checked by a plain byte scan for the markers a reader would find: the
``Exif\\0\\0`` header, ``GPS``, the XMP namespace, the fixture's SENTINEL and
the planted latitude rational. The tests that fail on bc27697b are the
defects reported to the author; the ones that pass are what held.
"""

from __future__ import annotations

import io
import struct
import time
import zlib

import _image_fixtures as fx
import pytest
from PIL import Image

from mycelium_core import storable
from mycelium_core.storable import (
    ImageRefused,
    NotStorable,
    StorableBytes,
    detect,
    ensure_storable,
    make_storable,
)

MP = 50_000_000
EXIF = b"Exif\x00\x00" + fx.build_exif(orientation=1, tag="ADV")
XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:Description '
    b'xmlns:xap="http://ns.adobe.com/xap/1.0/" '
    b'xmlns:exif="http://ns.adobe.com/exif/1.0/" '
    b'exif:GPSLatitude="45,4.2N" exif:GPSLongitude="7,41.9E"/></x:xmpmeta>'
)
# The planted latitude seconds, as the GPS IFD stores them (12.34").
LAT_RATIONAL = struct.pack("<II", 1234, 100)
MARKERS = (
    b"Exif\x00\x00",
    b"GPS",
    b"http://ns.adobe.com/xap",
    fx.SENTINEL,
    b"45,4.2N",
    LAT_RATIONAL,
)


def _leaks(data: bytes) -> list[bytes]:
    return [m for m in MARKERS if m in data]


def _seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _plain_jpeg(**options: object) -> bytes:
    buf = io.BytesIO()
    fx.two_tone().save(buf, "JPEG", **options)
    return buf.getvalue()


def _without_app0(jpeg: bytes) -> bytes:
    """The JPEG after SOI with Pillow's own JFIF APP0 removed."""
    body = jpeg[2:]
    if body[:2] == b"\xff\xe0":
        body = body[2 + struct.unpack(">H", body[2:4])[0] :]
    return body


def _plain_png() -> bytes:
    buf = io.BytesIO()
    fx.two_tone().save(buf, "PNG")
    return buf.getvalue()


def _plain_gif() -> bytes:
    buf = io.BytesIO()
    fx.two_tone().convert("P").save(buf, "GIF")
    return buf.getvalue()


def _subblocks(data: bytes) -> bytes:
    out = b"".join(
        bytes([len(data[i : i + 255])]) + data[i : i + 255] for i in range(0, len(data), 255)
    )
    return out + b"\x00"


def _gif_insert(ext: bytes) -> bytes:
    g = _plain_gif()
    at = g.find(b"\x21\xf9") if b"\x21\xf9" in g else g.find(b"\x2c")
    return g[:at] + ext + g[at:]


def _anmf_durations(webp: bytes) -> list[int]:
    """Frame durations read from the ANMF chunks themselves (24-bit LE at
    offset 12 of the payload), with no Pillow involved."""
    out, p = [], 12
    while p + 8 <= len(webp):
        fourcc = webp[p : p + 4]
        n = struct.unpack("<I", webp[p + 4 : p + 8])[0]
        if fourcc == b"ANMF":
            out.append(int.from_bytes(webp[p + 20 : p + 23], "little"))
        p += 8 + n + (n % 2)
    return out


# --------------------------------------------------------------------------
# What held: metadata in the places a camera, a phone or an editor writes it
# --------------------------------------------------------------------------


def _hostile_inputs() -> dict[str, bytes]:
    j = _plain_jpeg()
    pj = _plain_jpeg(progressive=True)
    first_sos = pj.find(b"\xff\xda")
    second_sos = pj.find(b"\xff\xda", first_sos + 2)
    p = _plain_png()
    iend = p.rfind(b"IEND") - 4
    return {
        "jpeg_two_exif_xmp_app13_app5": j[:2]
        + _seg(0xE1, EXIF)
        + _seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00" + XMP)
        + _seg(0xED, b"Photoshop 3.0\x008BIM\x04\x04\x00\x00\x00\x00\x00\x10GPS 45,4.2N.....")
        + _seg(0xE5, EXIF)
        + j[2:],
        "jpeg_exif_between_progressive_scans": pj[:second_sos] + _seg(0xE1, EXIF) + pj[second_sos:],
        "jpeg_mpf_second_image_with_exif_and_zip_trailer": j[:2]
        + _seg(0xE2, b"MPF\x00" + b"\x00" * 20)
        + j[2:]
        + j[:2]
        + _seg(0xE1, EXIF)
        + j[2:]
        + b"PK\x03\x04"
        + EXIF,
        "jpeg_fixture_rotated_thumbnail_gps": fx.jpeg_with_everything(orientation=6),
        "png_text_ztxt_itxt_before_idat_exif_after_idat_trailer": p[:33]
        + _png_chunk(b"tEXt", b"XML:com.adobe.xmp\x00" + XMP)
        + _png_chunk(b"zTXt", b"Comment\x00\x00" + zlib.compress(XMP))
        + _png_chunk(b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + XMP)
        + p[33:iend]
        + _png_chunk(b"eXIf", EXIF[6:])
        + p[iend:]
        + EXIF,
        "png_fixture_apng_rotated": fx.png_with_everything(orientation=6, frames=3),
        "webp_fixture_vp8x_exif_xmp": fx.webp_with_everything(),
        "webp_fixture_animated_rotated": fx.webp_with_everything(orientation=6, frames=3),
        "gif_comment_and_xmp_application_extension": _gif_insert(
            b"\x21\xfe"
            + _subblocks(XMP)
            + b"\x21\xff\x0bXMP DataXMP"
            + XMP
            + bytes(range(255, -1, -1))
            + b"\x00"
        ),
        "gif_fixture": fx.gif_with_everything(),
    }


@pytest.mark.parametrize("name", sorted(_hostile_inputs()))
def test_hostile_metadata_does_not_survive_the_byte_scan(name: str) -> None:
    data = _hostile_inputs()[name]
    assert _leaks(data), "the fixture must carry what it claims"
    out = make_storable(data, max_pixels=MP)
    assert _leaks(out) == []
    assert make_storable(bytes(out), max_pixels=MP) == out, "idempotent"


def test_heic_declared_as_jpeg_name_is_refused() -> None:
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    with pytest.raises(ImageRefused):
        make_storable(heic, max_pixels=MP)


def test_a_clean_jpeg_comes_back_byte_identical() -> None:
    j = _plain_jpeg(quality=90)
    assert make_storable(j, max_pixels=MP) == j


def test_cmyk_adobe_jpeg_rotated_keeps_its_colour() -> None:
    cmyk = Image.new("CMYK", (40, 20), (0, 200, 200, 30))
    buf = io.BytesIO()
    cmyk.save(buf, "JPEG", quality=95)
    j = buf.getvalue()
    rotated = j[:2] + _seg(0xE1, b"Exif\x00\x00" + fx.build_exif(orientation=6)) + j[2:]
    out = make_storable(rotated, max_pixels=MP)
    with Image.open(io.BytesIO(j)) as a, Image.open(io.BytesIO(out)) as b:
        assert b.size == (20, 40)
        pa = a.convert("RGB").getpixel((5, 5))
        pb = b.convert("RGB").getpixel((5, 5))
        assert all(abs(x - y) <= 6 for x, y in zip(pa, pb, strict=True)), (pa, pb)  # type: ignore[arg-type]


def test_a_subclass_or_a_copy_is_not_storable() -> None:
    import copy
    import pickle

    real = make_storable(b"hello", max_pixels=MP)

    class Sub(StorableBytes):
        pass

    with pytest.raises(NotStorable):
        StorableBytes(b"x", None, object())
    with pytest.raises(NotStorable):
        ensure_storable(bytes.__new__(Sub, b"x"))
    with pytest.raises(NotStorable):
        ensure_storable(copy.copy(real))
    with pytest.raises(NotStorable):
        ensure_storable(pickle.loads(pickle.dumps(real)))  # noqa: S301
    with pytest.raises(NotStorable):
        ensure_storable(real + b"")


# --------------------------------------------------------------------------
# Defects: each fails on bc27697b
# --------------------------------------------------------------------------


def _smuggled() -> dict[str, bytes]:
    j = _plain_jpeg()
    jfif = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    return {
        # JFIF APP0 with zero thumbnail dimensions, then a tail.
        "jpeg_jfif_app0_tail": b"\xff\xd8" + _seg(0xE0, jfif + XMP + EXIF) + _without_app0(j),
        # APP2 labelled ICC_PROFILE whose body is not an ICC profile.
        "jpeg_icc_profile_label_on_exif": j[:2]
        + _seg(0xE2, b"ICC_PROFILE\x00\x01\x01" + EXIF + XMP)
        + j[2:],
        # Adobe APP14 with a tail past its 12 bytes.
        "jpeg_adobe_app14_tail": j[:2]
        + _seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x01" + EXIF)
        + j[2:],
        # A kept PNG ancillary chunk with a body its spec does not allow.
        "png_bkgd_with_exif_body": _plain_png()[:33]
        + _png_chunk(b"bKGD", EXIF)
        + _plain_png()[33:],
        # NETSCAPE2.0 loop extension followed by extra sub-blocks.
        "gif_netscape_extra_subblocks": _gif_insert(
            b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00" + _subblocks(EXIF)
        ),
    }


@pytest.mark.parametrize("name", sorted(_smuggled()))
def test_defect1_kept_segments_are_copied_verbatim_with_whatever_they_carry(name: str) -> None:
    """The walk keeps a segment by its label and copies it whole: a JFIF,
    Adobe, ICC, bKGD or NETSCAPE block with EXIF/XMP appended survives."""
    data = _smuggled()[name]
    out = make_storable(data, max_pixels=MP)
    assert _leaks(out) == [], f"survived: {_leaks(out)}"


def test_defect2_a_progressive_jpeg_with_many_scans_costs_minutes_of_decode() -> None:
    """7000x7000 (49 Mpx, under the limit), orientation 6, its last scan
    repeated: every scan is a pass over the whole coefficient buffer. Measured
    on bc27697b: 200 extra scans 10.7 s, 2000 extra scans (a 0.3 MB upload)
    104 s, 181 MB RSS, in one of the two scrub workers."""
    buf = io.BytesIO()
    Image.new("L", (7000, 7000), 128).save(buf, "JPEG", progressive=True)
    j = buf.getvalue()
    sos = [k for k in range(len(j) - 1) if j[k] == 0xFF and j[k + 1] == 0xDA]
    last = j[sos[-1] : j.rfind(b"\xff\xd9")]
    exif6 = _seg(0xE1, b"Exif\x00\x00" + fx.build_exif(orientation=6))
    bomb = j[:2] + exif6 + j[2 : sos[-1]] + last * 100 + b"\xff\xd9"
    assert len(bomb) < 200_000
    started = time.perf_counter()
    try:
        make_storable(bomb, max_pixels=MP)
    except ImageRefused:
        pass
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"{elapsed:.1f} s for a {len(bomb)} byte upload"


def test_defect3_rotated_animated_webp_keeps_its_frame_durations() -> None:
    frames = [Image.new("RGB", (20, 10), (i * 60, 0, 0)) for i in range(3)]
    buf = io.BytesIO()
    frames[0].save(
        buf,
        "WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=[100, 250, 400],
        loop=2,
        exif=b"Exif\x00\x00" + fx.build_exif(orientation=6),
    )
    src = buf.getvalue()
    assert _anmf_durations(src) == [100, 250, 400]
    out = make_storable(src, max_pixels=MP)
    # Observed on bc27697b: [0, 100, 250] (each frame gets its predecessor's).
    assert _anmf_durations(out) == [100, 250, 400]


def test_defect4_the_jpeg_scan_walk_is_linear_python_over_ff00_pairs() -> None:
    """Entropy data made of FF 00 pairs: the walk steps two bytes per Python
    iteration. Measured on bc27697b: 94 MB (under the 100 MB streamed-image
    ceiling) took 18.2 s; this 8 MB case about 1.5 s."""
    buf = io.BytesIO()
    Image.new("L", (8, 8)).save(buf, "JPEG")
    j = buf.getvalue()
    i = j.find(b"\xff\xda")
    header_end = i + 2 + struct.unpack(">H", j[i + 2 : i + 4])[0]
    data = j[:header_end] + b"\xff\x00" * (4 * 1024 * 1024) + b"\xff\xd9"
    started = time.perf_counter()
    make_storable(data, max_pixels=MP)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5, f"{elapsed:.2f} s for {len(data) / 1e6:.0f} MB"


def test_defect5_a_heif_brand_past_the_first_64_bytes_is_still_heif() -> None:
    brands = b"isom" + b"\x00\x00\x00\x00" + b"mp41" * 14 + b"heic" + b"mif1"
    box = struct.pack(">I", 8 + len(brands)) + b"ftyp" + brands
    assert detect(box) is storable.RefusedFormat.HEIF
    with pytest.raises(ImageRefused):
        make_storable(box + b"\x00" * 64, max_pixels=MP)


def test_defect6_bytes_new_forges_a_storable_without_the_mint() -> None:
    forged = bytes.__new__(StorableBytes, EXIF)
    with pytest.raises(NotStorable):
        ensure_storable(forged)
