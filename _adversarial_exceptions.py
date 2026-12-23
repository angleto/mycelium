"""Adversarial cases whose input the product now refuses, each with the
measurement that justifies the refusal (task 18ed24d1, seventh round).

An adversarial assertion is never changed to pass. These cases were written
when the walk stored their input, and they assert what the stored file
holds; since the seventh round the input is refused, which stores nothing
and so leaks nothing, but the assertion as written cannot run. Each stays in
its suite, unchanged, and is expected to fail by refusal: ``conftest.py``
marks it ``xfail(strict=True, raises=ExpectedRefusal)``, and raises
``ExpectedRefusal`` only when the case failed with the exception its entry
names *and* the walk refused an image while it ran. So the run fails when
the input is stored again, cleaned or not: stored with its metadata, the
case fails on a leak assertion with no refusal behind it, which is not the
expected failure (until the eighth round an ``AssertionError`` entry
matched that failure too, and a leak would have stayed an expected one).
It fails too if the case fails any other way. The measurements are the
cells of ADR-0111's inventory named beside each, drawn by Chrome 159,
Firefox 153 and Pillow 12.2.

The upload paths ``api/tests/test_image_metadata_adversarial.py`` covers are
covered again, with the same assertions, by
``api/tests/test_image_metadata_storable_paths.py`` on a hostile JPEG the
walk stores.
"""

from __future__ import annotations

from dataclasses import dataclass


class ExpectedRefusal(Exception):
    """An excepted case failed as its entry says, while its input was
    refused. Raised only by ``conftest.py``, around the exception the case
    raised."""


@dataclass(frozen=True)
class Refused:
    # What the case fails with once its input is refused: the walk's
    # ``ImageRefused``, an ``AssertionError`` on the status of an upload, or
    # the ``DomainError`` an MCP tool raises where HTTP answers 400.
    raises: str
    why: str


_TURNED_APNG = Refused(
    "ImageRefused",
    "An animated PNG with an orientation: Firefox draws it upright, Chrome and "
    "Pillow turn it (png-acTL-turned, png-acTL-turned-exif-first).",
)
_TURNED_WEBP = Refused(
    "ImageRefused",
    "A WebP with an orientation: Chrome and Firefox never turn a WebP, Pillow "
    "turns one whose header flags its EXIF (webp-exif-*, webp-anim-turned).",
)
_XMP_BEFORE_EXIF = Refused(
    "AssertionError",
    "The hostile JPEG carries an XMP APP1 before its Exif APP1 with orientation "
    "6: Firefox reads only the first APP1 and draws it upright, Chrome and "
    "Pillow turn it (jpeg-exif-after-xmp). The upload answers 400.",
)

_XMP_BEFORE_EXIF_OVER_MCP = Refused(
    "DomainError",
    _XMP_BEFORE_EXIF.why.removesuffix(" The upload answers 400.") + " The MCP tool refuses it.",
)

EXCEPTIONS: dict[str, Refused] = {
    "core/tests/test_storable_adversarial.py::"
    "test_hostile_metadata_does_not_survive_the_byte_scan[png_fixture_apng_rotated]": _TURNED_APNG,
    "core/tests/test_storable_adversarial.py::"
    "test_hostile_metadata_does_not_survive_the_byte_scan[webp_fixture_animated_rotated]": (
        _TURNED_WEBP
    ),
    "core/tests/test_storable_adversarial.py::"
    "test_defect3_rotated_animated_webp_keeps_its_frame_durations": _TURNED_WEBP,
    "core/tests/test_storable_adversarial_r2.py::"
    "test_the_default_image_of_a_rotated_apng_does_not_join_the_animation": _TURNED_APNG,
    **{
        "core/tests/test_storable_adversarial_r3.py::"
        f"test_the_default_picture_does_not_show_through_the_frames[{case}]": _TURNED_APNG
        for case in (
            "blend-over-control",
            "blend-over-default-picture",
            "dispose-previous-control",
            "dispose-previous-default-picture",
        )
    },
    "core/tests/test_storable_adversarial.py::"
    "test_defect1_kept_segments_are_copied_verbatim_with_whatever_they_carry"
    "[gif_netscape_extra_subblocks]": Refused(
        "ImageRefused",
        "A NETSCAPE block that is not one 03 01 sub-block: Chrome and Firefox read "
        "different loop counts from such blocks, and Chrome fails on one with none "
        "(gif-loop-*).",
    ),
    "core/tests/test_storable_adversarial.py::"
    "test_defect1_kept_segments_are_copied_verbatim_with_whatever_they_carry"
    "[jpeg_icc_profile_label_on_exif]": Refused(
        "ImageRefused",
        "An ICC_PROFILE segment whose parts do not join into exactly one profile: "
        "which of those a reader applies the walk cannot tell, as Firefox applies "
        "one without its signature and Chrome the first of two (jpeg-icc-no-acsp, "
        "jpeg-icc-two-profiles).",
    ),
    **{
        f"api/tests/test_image_metadata_adversarial.py::{name}": _XMP_BEFORE_EXIF
        for name in (
            *(
                f"test_multipart_upload_under_a_lying_type_is_cleaned[{lie}-{kind}]"
                for kind in ("task", "note")
                for lie in (
                    "IMG.txt-text/plain",
                    "blob-application/octet-stream",
                    "photo.png-image/png",
                )
            ),
            "test_capability_upload_under_a_lying_type_is_cleaned",
            "test_streamed_upload_under_a_lying_type_is_cleaned",
            "test_avatar_under_a_lying_type_is_cleaned",
            "test_invoice_pdf_carries_no_exif_from_the_logo",
        )
    },
    "api/tests/test_image_metadata_adversarial.py::"
    "test_mcp_base64_upload_under_a_lying_type_is_cleaned": _XMP_BEFORE_EXIF_OVER_MCP,
}
