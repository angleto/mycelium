"""A file a person uploads comes back from the download byte for byte,
whatever metadata it carries (docs/adr/0111): nothing on the way strips,
turns, re-encodes or refuses it. Each image here carries what a rewriting
of images removed, position and orientation included.

Observed failing on db88ce06, which rewrote images as they were stored, in
every case: the bytes came back changed, or the upload was refused.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator

import pytest
from _fake_attachment_store import FakeAttachmentStore
from _upload_samples import IMAGE_UPLOADS
from httpx import ASGITransport, AsyncClient
from test_attachment_capability_upload import _route, _signup  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_mcp import server as mcp_server

_FORMATS = sorted(IMAGE_UPLOADS)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def _object_store() -> Iterator[None]:
    store = FakeAttachmentStore()
    set_attachment_store_override(lambda: store)
    try:
        yield
    finally:
        set_attachment_store_override(None)


async def _comes_back_as_sent(*, by: str, how: str, fmt: str) -> None:
    mime, data = IMAGE_UPLOADS[fmt]
    name = f"photo.{fmt}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        route, headers = f"/tasks/{tid}/attachments", h
        if how == "stream":
            route = f"/attachments/stream?filename={name}&task_id={tid}"
        if by == "capability":
            out = await mcp_server.upload_attachment_capability(
                token=token,
                org_id=ws,
                parent_kind="task",
                parent_id=tid,
                files=[f"/home/me/{name}"],
            )
            (up,) = out["uploads"]
            assert _route(up) == route.partition("?")[0]
            headers = up["headers"]
        if how == "stream":
            sent = await c.post(route, headers={**headers, "Content-Type": mime}, content=data)
        else:
            sent = await c.post(route, headers=headers, files={"file": (name, data, mime)})
        assert sent.is_success, sent.text
        assert sent.json()["size_bytes"] == len(data)
        got = await c.get(f"/attachments/{sent.json()['id']}/download", headers=h)
        assert got.status_code == 200, got.text
        assert _sha(got.content) == _sha(data)


@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize("by", ["session", "capability"])
async def test_an_upload_kept_in_the_database_comes_back_as_sent(by: str, fmt: str) -> None:
    await _comes_back_as_sent(by=by, how="form", fmt=fmt)


@pytest.mark.usefixtures("_object_store")
@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize(
    ("by", "how"), [("session", "form"), ("session", "stream"), ("capability", "stream")]
)
async def test_an_upload_kept_in_the_object_store_comes_back_as_sent(
    by: str, how: str, fmt: str
) -> None:
    await _comes_back_as_sent(by=by, how=how, fmt=fmt)


@pytest.mark.parametrize("fmt", ["jpeg", "png"])
async def test_an_avatar_comes_back_as_it_was_sent(fmt: str) -> None:
    mime, data = IMAGE_UPLOADS[fmt]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _, _ = await _signup(c)
        sent = await c.post(
            "/auth/me/avatar", headers=h, files={"file": (f"{uuid.uuid4().hex}.{fmt}", data, mime)}
        )
        assert sent.status_code == 200, sent.text
        got = await c.get("/auth/me/avatar", headers=h)
        assert _sha(got.content) == _sha(data)


@pytest.mark.parametrize("fmt", ["jpeg", "png"])
async def test_an_issuer_logo_comes_back_as_it_was_sent(fmt: str) -> None:
    """Observed failing with one byte appended where the service writes the
    logo: no other test compared a logo's bytes."""
    mime, data = IMAGE_UPLOADS[fmt]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _, _ = await _signup(c)
        owner = {**h, "X-Workspace-Role": "owner"}
        made = await c.post(
            "/issuer-profiles", headers=owner, json={"label": "Me", "legal_name": "Me SRL"}
        )
        logo = f"/issuer-profiles/{made.json()['id']}/logo"
        sent = await c.post(logo, headers=owner, files={"file": (f"logo.{fmt}", data, mime)})
        assert sent.status_code == 200, sent.text
        got = await c.get(logo, headers=owner)
        assert got.status_code == 200, got.text
        assert _sha(got.content) == _sha(data)
