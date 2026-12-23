"""Every route that stores an image stores it without its metadata.

The routes an image reaches storage through: the per-parent multipart upload
(a person in the SPA, an agent with a capability token), the MCP base64 tool,
the streaming upload, the avatar and the issuer logo. Each is driven with a
JPEG carrying GPS, a rotated orientation, an embedded thumbnail with GPS of
its own, XMP, IPTC and a comment (``_image_fixtures``), and what comes back
from the download route is read with ``exifread``, which shares no code with
the Pillow the server uses, and searched for the fixture's sentinel strings.

Observed failing against 8d8d3452 (before ``mycelium_core.storable``):
``test_api_upload_drops_gps`` downloaded the uploaded bytes unchanged, with
``GPS GPSLatitude`` and the ``JPEGThumbnail`` readable by exifread, and the
image 40x20 with its orientation still in EXIF.
"""

from __future__ import annotations

import base64
import hashlib
import io
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import _image_fixtures as fx
import exifread
import pytest
from _fake_attachment_store import FakeAttachmentStore
from httpx import ASGITransport, AsyncClient
from PIL import Image
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_mcp import server as mcp_server

_JPEG = fx.jpeg_with_everything(orientation=6)
_ISSUER = {
    "label": "Issuer",
    "legal_name": "Mario Rossi",
    "tax_code": "RSSMRA80A01H501U",
    "vat_number": "01112223334",
    "tax_regime": "RF01",
    "address": "Via Roma 1",
    "postal_code": "10100",
    "city": "Torino",
    "province": "TO",
}


async def _signup(c: AsyncClient) -> tuple[dict[str, str], str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    a = (await c.post("/auth/signup", json={"email": email, "password": "pw-strong-123"})).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    return h, a["workspace_id"], a["token"]


async def _task(c: AsyncClient, h: dict[str, str]) -> str:
    r = await c.post("/tasks", headers=h, json={"title": "photos"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def _assert_clean_and_upright(data: bytes) -> None:
    assert fx.SENTINEL not in data
    assert b"Exif\x00\x00" not in data
    assert dict(exifread.process_file(io.BytesIO(data), details=True)) == {}
    with Image.open(io.BytesIO(data)) as im:
        assert im.size == (20, 40), "the orientation is in the pixels"
        rgb = im.convert("RGB")
        assert rgb.getpixel((10, 5))[0] > 180  # type: ignore[index]  # red on top
        assert rgb.getpixel((10, 35))[2] > 180  # type: ignore[index]  # blue below


async def _download(c: AsyncClient, h: dict[str, str], att_id: str) -> bytes:
    r = await c.get(f"/attachments/{att_id}/download", headers=h)
    assert r.status_code == 200, r.text
    return r.content


def test_fixture_has_gps_for_the_independent_reader() -> None:
    tags = exifread.process_file(io.BytesIO(_JPEG), details=True)
    assert "GPS GPSLatitude" in tags and "JPEGThumbnail" in tags


async def test_api_upload_drops_gps() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        tid = await _task(c, h)
        up = await c.post(
            f"/tasks/{tid}/attachments",
            headers=h,
            files={"file": ("IMG_0001.jpg", _JPEG, "image/jpeg")},
        )
        assert up.status_code == 200, up.text
        body = up.json()
        stored = await _download(c, h, body["id"])
        _assert_clean_and_upright(stored)
        assert body["size_bytes"] == len(stored)
        assert body["mime_type"] == "image/jpeg"


async def test_a_jpeg_named_as_text_is_cleaned_and_typed_by_its_content() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        tid = await _task(c, h)
        up = await c.post(
            f"/tasks/{tid}/attachments",
            headers=h,
            files={"file": ("notes.txt", _JPEG, "text/plain")},
        )
        assert up.status_code == 200, up.text
        assert up.json()["mime_type"] == "image/jpeg"
        _assert_clean_and_upright(await _download(c, h, up.json()["id"]))


async def test_a_file_that_is_not_an_image_is_stored_unchanged() -> None:
    payload = b"lat 45.0703, lon 7.6869\n" * 50
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        tid = await _task(c, h)
        up = await c.post(
            f"/tasks/{tid}/attachments",
            headers=h,
            files={"file": ("track.txt", payload, "text/plain")},
        )
        stored = await _download(c, h, up.json()["id"])
        assert hashlib.sha256(stored).digest() == hashlib.sha256(payload).digest()


async def test_the_same_photo_uploaded_twice_is_stored_identically() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        tid = await _task(c, h)
        ids = []
        for _ in range(2):
            r = await c.post(
                f"/tasks/{tid}/attachments",
                headers=h,
                files={"file": ("a.jpg", _JPEG, "image/jpeg")},
            )
            ids.append(r.json()["id"])
        first, second = [await _download(c, h, i) for i in ids]
        assert first == second


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64, "image_format"),
        (fx.png_canvas(60_000, 60_000), "image_too_large"),
        (_JPEG[:300], "image_unreadable"),
    ],
    ids=["heic", "bomb", "truncated"],
)
async def test_an_image_that_cannot_be_cleaned_is_refused_and_not_stored(
    data: bytes, code: str
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        tid = await _task(c, h)
        up = await c.post(
            f"/tasks/{tid}/attachments",
            headers=h,
            files={"file": ("IMG.HEIC", data, "image/heic")},
        )
        assert up.status_code == 400, up.text
        assert up.json()["code"].startswith(f"attachment.{code}")
        assert (await c.get(f"/tasks/{tid}/attachments", headers=h)).json() == []


async def test_capability_upload_drops_gps() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        await stdio_agent(token, ws)
        tid = await _task(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="task", parent_id=tid, files=["/home/me/IMG_2.jpg"]
        )
        up = out["uploads"][0]
        r = await c.post(
            urlsplit(up["endpoint"]).path.removeprefix("/api"),
            headers=up["headers"],
            files={"file": ("IMG_2.jpg", _JPEG, "image/jpeg")},
        )
        assert r.status_code == 200, r.text
        _assert_clean_and_upright(await _download(c, h, r.json()["id"]))


async def test_mcp_base64_upload_drops_gps() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        await stdio_agent(token, ws)
        tid = await _task(c, h)
        out = await mcp_server.upload_attachment(
            token=token,
            org_id=ws,
            filename="IMG_3.jpg",
            data_b64=base64.b64encode(_JPEG).decode("ascii"),
            task_id=tid,
        )
        stored = await _download(c, h, out["id"])
        _assert_clean_and_upright(stored)
        assert out["size_bytes"] == len(stored)


@pytest.fixture
def _streaming_store() -> Iterator[FakeAttachmentStore]:
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


async def test_streamed_upload_drops_gps(_streaming_store: FakeAttachmentStore) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        tid = await _task(c, h)
        r = await c.post(
            # Neither the name nor the declared type says JPEG: the content does.
            f"/attachments/stream?filename=IMG_4.bin&task_id={tid}",
            headers={**h, "Content-Type": "application/octet-stream"},
            content=_JPEG,
        )
        assert r.status_code == 201, r.text
        body: dict[str, Any] = r.json()
        [(stored, content_type)] = _streaming_store.objects.values()
        _assert_clean_and_upright(stored)
        assert content_type == body["mime_type"] == "image/jpeg"
        assert body["size_bytes"] == len(stored)
        assert await _download(c, h, body["id"]) == stored


async def test_avatar_drops_gps() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        up = await c.post(
            "/auth/me/avatar",
            headers={"Authorization": h["Authorization"]},
            # Declared PNG, is a JPEG: the stored type follows the content.
            files={"file": ("me.png", _JPEG, "image/png")},
        )
        assert up.status_code == 200, up.text
        got = await c.get("/auth/me/avatar", headers={"Authorization": h["Authorization"]})
        _assert_clean_and_upright(got.content)
        assert got.headers["content-type"] == "image/jpeg"


async def test_issuer_logo_drops_gps() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        h = {**h, "X-Workspace-Role": "owner"}  # the issuer logo is the owner's
        made = await c.post("/issuer-profiles", headers=h, json=_ISSUER)
        assert made.status_code in (200, 201), made.text
        issuer = made.json()
        up = await c.post(
            f"/issuer-profiles/{issuer['id']}/logo",
            headers=h,
            files={"file": ("logo.jpg", _JPEG, "image/jpeg")},
        )
        assert up.status_code == 200, up.text
        got = await c.get(f"/issuer-profiles/{issuer['id']}/logo", headers=h)
        _assert_clean_and_upright(got.content)


async def test_a_logo_whose_content_is_not_png_or_jpeg_is_refused() -> None:
    """The declared type was never sniffed; the content is now, and a GIF
    declared as PNG is not a letterhead reportlab is promised."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        h = {**h, "X-Workspace-Role": "owner"}
        made = await c.post("/issuer-profiles", headers=h, json=_ISSUER)
        assert made.status_code in (200, 201), made.text
        up = await c.post(
            f"/issuer-profiles/{made.json()['id']}/logo",
            headers=h,
            files={"file": ("logo.png", fx.gif_with_everything(frames=1), "image/png")},
        )
        assert up.status_code == 400, up.text
