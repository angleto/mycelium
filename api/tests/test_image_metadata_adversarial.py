"""Adversarial verification of task 18ed24d1 through every writer and reader.

Written by a verifier that did not write the change. A JPEG carrying EXIF
(GPS, MakerNote, thumbnail), a second EXIF in APP5, XMP with GPS, an IPTC
APP13 and a trailer is sent through each writer under a declared type and a
name that lie about it; what comes back from each reader (the download
route, the avatar, the logo, the invoice PDF and the images embedded in it)
is scanned byte for byte. HEIC declared as ``image/jpeg`` must be refused on
every writer, and nothing stored.
"""

from __future__ import annotations

import base64
import re
import struct
import uuid
import zlib
from collections.abc import Iterator
from urllib.parse import urlsplit

import _image_fixtures as fx
import pytest
from _fake_attachment_store import FakeAttachmentStore
from httpx import ASGITransport, AsyncClient
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_mcp import server as mcp_server

XMP = (
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:Description '
    b'xmlns:xap="http://ns.adobe.com/xap/1.0/" '
    b'xmlns:exif="http://ns.adobe.com/exif/1.0/" '
    b'exif:GPSLatitude="45,4.2N" exif:GPSLongitude="7,41.9E"/></x:xmpmeta>'
)
LAT_RATIONAL = struct.pack("<II", 1234, 100)
MARKERS = (
    b"Exif\x00\x00",
    b"GPS",
    b"http://ns.adobe.com/xap",
    fx.SENTINEL,
    b"45,4.2N",
    LAT_RATIONAL,
)
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 200


def _seg(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _hostile_jpeg() -> bytes:
    base = fx.jpeg_with_everything(orientation=6)
    exif2 = b"Exif\x00\x00" + fx.build_exif(orientation=1, tag="APP5")
    return (
        base[:2]
        + _seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00" + XMP)
        + _seg(0xED, b"Photoshop 3.0\x008BIM\x04\x04\x00\x00\x00\x00\x00\x10GPS 45,4.2N.....")
        + _seg(0xE5, exif2)
        + base[2:]
        + b"PK\x03\x04"
        + exif2
    )


JPEG = _hostile_jpeg()


def _leaks(data: bytes) -> list[bytes]:
    return [m for m in MARKERS if m in data]


def test_the_hostile_jpeg_carries_every_marker() -> None:
    assert _leaks(JPEG) == list(MARKERS)


async def _signup(c: AsyncClient) -> tuple[dict[str, str], str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    a = (await c.post("/auth/signup", json={"email": email, "password": "pw-strong-123"})).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    return h, a["workspace_id"], a["token"]


async def _parent(c: AsyncClient, h: dict[str, str], kind: str) -> str:
    if kind == "task":
        r = await c.post("/tasks", headers=h, json={"title": "photos"})
    else:
        r = await c.post("/notes", headers=h, json={"kind": "text", "title": "photos"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _download(c: AsyncClient, h: dict[str, str], att_id: str) -> bytes:
    r = await c.get(f"/attachments/{att_id}/download", headers=h)
    assert r.status_code == 200, r.text
    return r.content


LIES = [
    ("IMG.txt", "text/plain"),
    ("blob", "application/octet-stream"),
    ("photo.png", "image/png"),
]


@pytest.mark.parametrize("kind", ["task", "note"])
@pytest.mark.parametrize(("name", "declared"), LIES)
async def test_multipart_upload_under_a_lying_type_is_cleaned(
    kind: str, name: str, declared: str
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        pid = await _parent(c, h, kind)
        up = await c.post(
            f"/{kind}s/{pid}/attachments", headers=h, files={"file": (name, JPEG, declared)}
        )
        assert up.status_code == 200, up.text
        stored = await _download(c, h, up.json()["id"])
        assert _leaks(stored) == []
        assert up.json()["size_bytes"] == len(stored)
        assert up.json()["mime_type"] == "image/jpeg"


async def test_capability_upload_under_a_lying_type_is_cleaned() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        await stdio_agent(token, ws)
        tid = await _parent(c, h, "task")
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="task", parent_id=tid, files=["/x/readme.txt"]
        )
        up = out["uploads"][0]
        r = await c.post(
            urlsplit(up["endpoint"]).path.removeprefix("/api"),
            headers=up["headers"],
            files={"file": ("readme.txt", JPEG, "text/plain")},
        )
        assert r.status_code == 200, r.text
        stored = await _download(c, h, r.json()["id"])
        assert _leaks(stored) == []
        # The download path with a read capability, not the bearer.
        cap = await c.post(
            "/attachments/capability", headers=h, json={"parent_kind": "task", "parent_id": tid}
        )
        assert cap.status_code == 201, cap.text
        via_cap = await c.get(
            f"/attachments/{r.json()['id']}/download",
            headers={"Authorization": f"Bearer {cap.json()['token']}"},
        )
        assert via_cap.status_code == 200, via_cap.text
        assert _leaks(via_cap.content) == []


async def test_mcp_base64_upload_under_a_lying_type_is_cleaned() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        await stdio_agent(token, ws)
        nid = await _parent(c, h, "note")
        out = await mcp_server.upload_attachment(
            token=token,
            org_id=ws,
            filename="data.csv",
            data_b64=base64.b64encode(JPEG).decode("ascii"),
            note_id=nid,
            mime_type="text/csv",
        )
        stored = await _download(c, h, out["id"])
        assert _leaks(stored) == []
        assert out["size_bytes"] == len(stored)


@pytest.fixture
def _streaming_store() -> Iterator[FakeAttachmentStore]:
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


async def test_streamed_upload_under_a_lying_type_is_cleaned(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        nid = await _parent(c, h, "note")
        r = await c.post(
            f"/attachments/stream?filename=log.txt&note_id={nid}",
            headers={**h, "Content-Type": "text/plain"},
            content=JPEG,
        )
        assert r.status_code == 201, r.text
        [(stored, ctype)] = _streaming_store.objects.values()
        assert _leaks(stored) == []
        assert ctype == "image/jpeg"
        assert _leaks(await _download(c, h, r.json()["id"])) == []


async def test_heic_declared_as_jpeg_is_refused_on_every_attachment_writer(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        await stdio_agent(token, ws)
        tid = await _parent(c, h, "task")
        multipart = await c.post(
            f"/tasks/{tid}/attachments", headers=h, files={"file": ("IMG.jpg", HEIC, "image/jpeg")}
        )
        assert multipart.status_code == 400, multipart.text
        streamed = await c.post(
            f"/attachments/stream?filename=IMG.jpg&task_id={tid}",
            headers={**h, "Content-Type": "image/jpeg"},
            content=HEIC,
        )
        assert streamed.status_code == 400, streamed.text
        with pytest.raises(Exception, match="HEIC"):
            await mcp_server.upload_attachment(
                token=token,
                org_id=ws,
                filename="IMG.jpg",
                data_b64=base64.b64encode(HEIC).decode("ascii"),
                task_id=tid,
                mime_type="image/jpeg",
            )
        assert (await c.get(f"/tasks/{tid}/attachments", headers=h)).json() == []
        assert _streaming_store.objects == {}
        avatar = await c.post(
            "/auth/me/avatar",
            headers={"Authorization": h["Authorization"]},
            files={"file": ("me.jpg", HEIC, "image/jpeg")},
        )
        assert avatar.status_code == 400, avatar.text


async def test_avatar_under_a_lying_type_is_cleaned() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        auth = {"Authorization": h["Authorization"]}
        up = await c.post(
            "/auth/me/avatar", headers=auth, files={"file": ("me.png", JPEG, "image/png")}
        )
        assert up.status_code == 200, up.text
        got = await c.get("/auth/me/avatar", headers=auth)
        assert _leaks(got.content) == []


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
_CLIENT = {
    "name": "Acme",
    "legal_name": "ACME S.R.L.",
    "country_code": "IT",
    "vat_number": "02223334448",
    "tax_code": "02223334448",
    "address": "Via Fonte 1",
    "postal_code": "00142",
    "city": "Roma",
    "province": "RM",
    "sdi_code": "WXYZ123",
}


async def test_invoice_pdf_carries_no_exif_from_the_logo() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _tok = await _signup(c)
        h = {**h, "X-Workspace-Role": "owner"}
        issuer = (await c.post("/issuer-profiles", headers=h, json=_ISSUER)).json()
        up = await c.post(
            f"/issuer-profiles/{issuer['id']}/logo",
            headers=h,
            files={"file": ("logo.jpg", JPEG, "image/jpeg")},
        )
        assert up.status_code == 200, up.text
        logo = await c.get(f"/issuer-profiles/{issuer['id']}/logo", headers=h)
        assert _leaks(logo.content) == []
        client = (await c.post("/clients", headers=h, json=_CLIENT)).json()
        inv = (
            await c.post(
                "/invoices",
                headers=h,
                json={"client_tag_id": client["id"], "year": 2026, "series": "A"},
            )
        ).json()
        line = await c.post(
            f"/invoices/{inv['id']}/lines",
            headers=h,
            json={
                "expected_version": inv["version"],
                "description": "Consulting",
                "unit_price": "100.00",
                "quantity": "1",
            },
        )
        assert line.status_code in (200, 201), line.text
        pdf = await c.get(f"/invoices/{inv['id']}/pdf", headers=h)
        assert pdf.status_code == 200, pdf.text
        assert pdf.content.startswith(b"%PDF")
        assert _leaks(pdf.content) == []
        images = _pdf_images(pdf.content)
        assert images, "the logo is embedded in the PDF"
        for name, data in images.items():
            assert _leaks(data) == [], name


def _pdf_images(pdf: bytes) -> dict[str, bytes]:
    """Every image stream embedded in ``pdf``, with the text encoding and the
    compression around it undone: a JPEG comes out as the file that was put
    in. Read here and not by poppler's pdfimages, which the CI host lacks."""
    out = {}
    for n, m in enumerate(
        re.finditer(rb"<<((?:(?!>>|stream).)*?/Subtype\s*/Image.*?)>>\s*stream\r?\n", pdf, re.S)
    ):
        data = pdf[m.end() : pdf.index(b"endstream", m.end())].strip()
        filters = re.search(rb"/Filter\s*(\[[^\]]*\]|/\w+)", m.group(1))
        for name in re.findall(rb"/(\w+)", filters.group(1)) if filters else []:
            if name in (b"ASCII85Decode", b"A85"):
                data = base64.a85decode(data.removesuffix(b"~>"))
            elif name in (b"FlateDecode", b"Fl"):
                data = zlib.decompress(data)
            else:
                assert name == b"DCTDecode", name
                assert data.startswith(b"\xff\xd8"), "not the JPEG the filter says"
        out[f"img-{n}"] = data
    assert len(out) == len(re.findall(rb"/Subtype\s*/Image", pdf)), "an image was not read"
    return out
