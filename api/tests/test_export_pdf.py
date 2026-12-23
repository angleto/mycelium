"""/export/pdf: WeasyPrint renders markdown editor HTML to a vector
PDF. The endpoint must be authenticated, must return a non-trivial
``application/pdf``, and the bytes must start with the PDF signature
so we know we got an actual document (not an HTML error page)."""

from __future__ import annotations

import io
import uuid

from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageFile

from mycelium_api.main import app
from mycelium_core.storable import make_storable


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def test_export_pdf_returns_real_pdf() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        a = (
            await c.post(
                "/auth/signup",
                json={"email": _email(), "password": "pw-strong-123"},
            )
        ).json()
        h = {
            "Authorization": f"Bearer {a['token']}",
            "X-Workspace-Id": a["workspace_id"],
        }

        body_html = (
            "<h1>Hello</h1>"
            "<p>Body with <strong>bold</strong> and a "
            '<a href="https://example.com">link</a>.</p>'
            "<ul><li>one</li><li>two</li></ul>"
            "<pre><code>print('x')</code></pre>"
        )
        r = await c.post(
            "/export/pdf",
            headers=h,
            json={"title": "My export / draft 1", "html": body_html},
        )
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/pdf"
        assert "attachment" in r.headers["content-disposition"]
        # Forbidden char slugified to '-', not silently dropped.
        assert 'filename="My export - draft 1.pdf"' in r.headers["content-disposition"]
        body = r.content
        # %PDF-1.x signature; rules out an HTML error page being
        # returned with the wrong content-type.
        assert body[:5] == b"%PDF-", body[:64]
        # WeasyPrint output for a heading + paragraph + list weighs in
        # at several KB; under 1 KB would mean we serialised an empty
        # document.
        assert len(body) > 1024


async def test_an_export_leaves_pillow_as_the_upload_walk_reads_it() -> None:
    """WeasyPrint sets Pillow's ``LOAD_TRUNCATED_IMAGES`` for the process at
    import, and the upload walk asks Pillow with its defaults what it draws
    (ADR-0111, point 3): the API process, an export rendered, still runs
    Pillow with them, and an upload is still walked.

    Found by the eighth round's gate: with the flag set, the walk run in the
    same pytest worker as the API's suites stored a PNG whose zTXt Pillow
    fails on (``png-text-ztxt-over-1-mb``), which it refuses run alone.
    Seen failing on d88f350b, 2026-12-23: the flag was True after an
    export."""
    await test_export_pdf_returns_real_pdf()
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
    buffer = io.BytesIO()
    Image.new("L", (1, 1)).save(buffer, "PNG")
    png = buffer.getvalue()
    assert make_storable(png, max_pixels=1_000) is not None


async def test_export_pdf_requires_auth() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/export/pdf", json={"title": "x", "html": "<p>x</p>"})
        assert r.status_code == 401


async def test_export_pdf_rejects_huge_payload() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        a = (
            await c.post(
                "/auth/signup",
                json={"email": _email(), "password": "pw-strong-123"},
            )
        ).json()
        h = {
            "Authorization": f"Bearer {a['token']}",
            "X-Workspace-Id": a["workspace_id"],
        }
        # 9 MiB > the 8 MiB cap.
        huge = "<p>" + ("a" * (9 * 1024 * 1024)) + "</p>"
        r = await c.post("/export/pdf", headers=h, json={"title": "huge", "html": huge})
        assert r.status_code == 413
