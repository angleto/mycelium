"""Shared raster-image validation for stored binary images (issuer
letterhead logos and user avatars). One place for the size cap, the accepted
MIME allowlist, and the "is this actually a decodable raster?" gate, so a
non-image blob can never be persisted and then 500 a later render.

It is also where the services turn bytes into ``StorableBytes`` (the metadata
of an image removed, see ``mycelium_core.storable``) and a refusal into the
domain error a caller reads, so attachments, avatars and logos answer the
same refusal with the same code.
"""

from __future__ import annotations

from typing import assert_never

from mycelium_core.config import get_settings
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.storable import ImageRefused, RefusalReason, StorableBytes, scrub

# Cap a stored image (logo / avatar) so a row never carries an oversized blob;
# a QR/mycelium PNG or a letterhead logo sits comfortably under this.
IMAGE_MAX_BYTES = 512 * 1024
# Client-declared MIME allowlist (never sniffed): the raster formats reportlab
# can draw into a PDF and a browser can render directly.
IMAGE_MIMES = frozenset({"image/png", "image/jpeg"})


def image_is_decodable(data: bytes) -> bool:
    """True iff ``data`` is a FULLY decodable raster (header AND pixels).
    ``getSize`` only parses the header; ``getRGBData`` forces the full pixel
    decode, so a truncated/corrupt body is caught here instead of later at
    draw time (which would crash a PDF render). Reportlab's ImageReader
    delegates to PIL when present, else its own PNG reader. Reportlab is
    imported lazily so importing this module stays cheap on hot paths."""
    from io import BytesIO

    from reportlab.lib.utils import ImageReader

    try:
        reader = ImageReader(BytesIO(data))
        if not all(reader.getSize()):
            return False
        reader.getRGBData()
    except Exception:
        return False
    return True


def refusal_error(exc: ImageRefused) -> DomainError:
    """The domain error for an image ``storable`` would not let through."""
    cfg = get_settings()
    match exc.reason:
        case RefusalReason.UNSUPPORTED_FORMAT:
            return DomainError(
                MessageCode.ATTACHMENT_IMAGE_FORMAT_UNSUPPORTED, format=exc.format_name or "?"
            )
        case RefusalReason.UNREADABLE:
            return DomainError(MessageCode.ATTACHMENT_IMAGE_UNREADABLE)
        case RefusalReason.TOO_MANY_PIXELS | RefusalReason.TOO_LARGE:
            return DomainError(
                MessageCode.ATTACHMENT_IMAGE_TOO_LARGE,
                max_pixels=cfg.attachment_image_max_pixels,
                max_bytes=cfg.attachment_max_bytes_ceiling,
            )
        case _:
            assert_never(exc.reason)


async def storable_or_refuse(data: bytes) -> StorableBytes:
    """``data`` cleared for storage, or the domain error that refuses it."""
    try:
        return await scrub(data, max_pixels=get_settings().attachment_image_max_pixels)
    except ImageRefused as exc:
        raise refusal_error(exc) from exc
