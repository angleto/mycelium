"""One uploaded file of each image format, carrying metadata a person may
find in their own: a photo's EXIF with its position and orientation, text,
XMP. What the tests of storage compare is the bytes, so each is written once
here. Repo-root module so both core/tests and api/tests can import it (the
root conftest puts this dir on sys.path)."""

from __future__ import annotations

import io
from typing import Any

from PIL import Image
from PIL.PngImagePlugin import PngInfo

_ORIENTATION = 0x0112
_MODEL = 0x0110
_GPS = 0x8825


def _exif() -> bytes:
    exif = Image.Exif()
    exif[_MODEL] = "Phone 1"
    exif[_ORIENTATION] = 6
    exif[_GPS] = {1: "N", 2: (45.0, 39.0, 0.0), 3: "E", 4: (13.0, 46.0, 0.0)}
    return exif.tobytes()


def _image(fmt: str, **save: Any) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (6, 4), (200, 30, 60)).save(out, fmt, **save)
    return out.getvalue()


def _png() -> bytes:
    info = PngInfo()
    info.add_text("Location", "45.65 N 13.76 E")
    return _image("PNG", exif=_exif(), pnginfo=info)


# A HEIC's opening box and an Exif item's bytes: Pillow writes no HEIC, and
# nothing that stores a file has to decode one.
_HEIC = (
    b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
    + (8 + 4 + len(_exif())).to_bytes(4, "big")
    + b"mdat\x00\x00\x00\x00"
    + _exif()
)

IMAGE_UPLOADS: dict[str, tuple[str, bytes]] = {
    "jpeg": ("image/jpeg", _image("JPEG", exif=_exif(), comment=b"at home")),
    "png": ("image/png", _png()),
    "webp": ("image/webp", _image("WEBP", exif=_exif(), xmp=b"<x:xmpmeta/>")),
    "gif": ("image/gif", _image("GIF", comment=b"at home")),
    "heic": ("image/heic", _HEIC),
}
