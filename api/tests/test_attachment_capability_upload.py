"""The agent's upload path end to end: MCP mints, REST receives.

``upload_attachment_capability`` mints one single-use ``attachment:write``
token per file; each curl it returns is a multipart POST to the task's
attachments route, authenticated by that token alone (no PAT, no
X-Workspace-Id). This drives the same POST through the ASGI app with the
minted header, so what is checked is the pair as an agent meets it: the
upload lands, the response carries the ``markdown_ref`` to paste, a token
authenticates exactly one upload, and a token minted for one task does not
open another.

Origin: 2026-11-22, an agent attached four PDFs this way and then had to
build ``[name](/attachments/<id>/download)`` by hand for each, because only
the base64 MCP tool returned the reference. Observed failing (2026-11-22)
against the REST schema without ``markdown_ref``: KeyError on the upload
response.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from _fake_attachment_store import FakeAttachmentStore
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.config import get_settings
from mycelium_core.errors import AuthError
from mycelium_mcp import server as mcp_server

_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


async def _signup(c: AsyncClient) -> tuple[dict[str, str], str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    a = (await c.post("/auth/signup", json={"email": email, "password": "pw-strong-123"})).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    await stdio_agent(a["token"], a["workspace_id"])
    return h, a["workspace_id"], a["token"]


def _route(upload: dict[str, Any]) -> str:
    """The public endpoint is the SPA origin + ``/api``; the ASGI app is
    mounted without that prefix (the proxy strips it)."""
    path = urlsplit(upload["endpoint"]).path
    assert path.startswith("/api/")
    return path.removeprefix("/api")


async def test_minted_uploads_land_and_answer_with_a_markdown_ref() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        out = await mcp_server.upload_attachment_capability(
            token=token,
            org_id=ws,
            parent_kind="task",
            parent_id=tid,
            files=["/home/me/q/fattura giugno.pdf", "/home/me/q/fattura luglio.pdf"],
        )
        refs = []
        for up, name in zip(
            out["uploads"], ["fattura giugno.pdf", "fattura luglio.pdf"], strict=True
        ):
            r = await c.post(
                _route(up),
                headers=up["headers"],
                files={"file": (name, _PDF, "application/pdf")},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["task_id"] == tid
            assert body["size_bytes"] == len(_PDF)
            assert body["markdown_ref"] == f"[{name}](/attachments/{body['id']}/download)"
            refs.append(body["markdown_ref"])

        # The list carries the same reference, so it is not a property of the
        # upload response alone.
        listed = (await c.get(f"/tasks/{tid}/attachments", headers=h)).json()
        assert sorted(a["markdown_ref"] for a in listed) == sorted(refs)


async def test_a_minted_token_authenticates_one_upload_only() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="task", parent_id=tid
        )
        up = out["uploads"][0]
        first = await c.post(
            _route(up), headers=up["headers"], files={"file": ("a.pdf", _PDF, "application/pdf")}
        )
        assert first.status_code == 200, first.text
        again = await c.post(
            _route(up), headers=up["headers"], files={"file": ("b.pdf", _PDF, "application/pdf")}
        )
        assert again.status_code == 401, again.text
        assert len((await c.get(f"/tasks/{tid}/attachments", headers=h)).json()) == 1


async def test_a_token_minted_for_one_task_does_not_open_another() -> None:
    """Capability.sym, ``KSTEP_KEEPS`` (a request holds a grant for the object
    it asks for). Observed failing on 2026-12-21 with the object's comparison
    taken out of ``deps._capability_or_bearer``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        other = (await c.post("/tasks", headers=h, json={"title": "U"})).json()["id"]
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="task", parent_id=tid
        )
        r = await c.post(
            f"/tasks/{other}/attachments",
            headers=out["uploads"][0]["headers"],
            files={"file": ("a.pdf", _PDF, "application/pdf")},
        )
        assert r.status_code in (401, 403, 404), r.text
        assert (await c.get(f"/tasks/{other}/attachments", headers=h)).json() == []


# --- the same capability on a streaming store --------------------------------
#
# Origin: 2026-12-02, archiving voice recordings (an hour of audio is past the
# 10 MiB buffered cap) needed the streaming route, which accepted only a bearer:
# an agent had to hold a long-lived personal token to use it. On a store that
# streams, the minted curl now goes to ``POST /attachments/stream`` with the
# single-use capability. Observed failing (2026-12-02) against the code without
# this change: the minted endpoint was the multipart route (first test), and
# the stream route answered 401 to a capability (the others).

_AUDIO = b"ID3\x04\x00" + b"\xff\xfb\x90\x00" * 40_000  # ~160 KiB, several chunks


@pytest.fixture
def _streaming_store() -> Iterator[FakeAttachmentStore]:
    """A store that streams, through the override only, so the cached
    settings are never mutated (see ``test_attachment_store_s3``)."""
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


def _target(upload: dict[str, Any]) -> str:
    """Path and query of the minted endpoint, without the ``/api`` prefix."""
    parts = urlsplit(upload["endpoint"])
    assert parts.path.startswith("/api/")
    return parts.path.removeprefix("/api") + (f"?{parts.query}" if parts.query else "")


async def _note(c: AsyncClient, h: dict[str, str], title: str = "N") -> str:
    r = await c.post("/notes", headers=h, json={"kind": "text", "title": title, "text": title})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def test_on_a_streaming_store_the_minted_curl_streams_and_lands(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token,
            org_id=ws,
            parent_kind="note",
            parent_id=nid,
            files=["/home/me/rec/riunione 2 dicembre.mp3"],
        )
        assert out["max_bytes"] == get_settings().attachment_stream_max_bytes
        up = out["uploads"][0]
        parts = urlsplit(up["endpoint"])
        assert parts.path == "/api/attachments/stream"
        assert parse_qs(parts.query) == {
            "filename": ["riunione 2 dicembre.mp3"],
            "note_id": [nid],
        }
        assert "--upload-file '/home/me/rec/riunione 2 dicembre.mp3'" in up["curl"]
        assert " -F " not in up["curl"]
        assert up["headers"]["Content-Type"] == "audio/mpeg"

        r = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["note_id"] == nid
        assert body["filename"] == "riunione 2 dicembre.mp3"
        assert body["mime_type"] == "audio/mpeg"
        assert body["size_bytes"] == len(_AUDIO)
        assert body["markdown_ref"].endswith(f"(/attachments/{body['id']}/download)")
        # Bytes went to the object store, and come back identical.
        assert [v[0] for v in _streaming_store.objects.values()] == [_AUDIO]
        got = await c.get(f"/attachments/{body['id']}/download", headers=h)
        assert got.status_code == 200 and got.content == _AUDIO


async def test_a_streaming_capability_authenticates_one_upload_only(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/x/a.mp3"]
        )
        up = out["uploads"][0]
        first = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
        assert first.status_code == 201, first.text
        again = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
        assert again.status_code == 401, again.text
        assert len((await c.get(f"/notes/{nid}/attachments", headers=h)).json()) == 1
        assert len(_streaming_store.objects) == 1


async def test_a_failed_stream_leaves_the_capability_unspent(
    _streaming_store: FakeAttachmentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token is claimed before the body is read, in the request's
    transaction: an upload that fails rolls the claim back, so the same
    curl can be run again."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/x/a.mp3"]
        )
        up = out["uploads"][0]
        monkeypatch.setattr(get_settings(), "attachment_stream_max_bytes", 16, raising=True)
        too_big = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
        assert too_big.status_code == 400, too_big.text
        assert too_big.json()["code"] == "attachment.too_large"
        monkeypatch.undo()
        retry = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
        assert retry.status_code == 201, retry.text


async def test_a_streaming_capability_does_not_open_another_parent(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        other = await _note(c, h, "other")
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/x/a.mp3"]
        )
        auth = out["uploads"][0]["headers"]
        for query in (
            f"note_id={other}",
            f"task_id={tid}",
            f"note_id={nid}&task_id={tid}",
            "",
        ):
            r = await c.post(
                f"/attachments/stream?filename=a.mp3&{query}", headers=auth, content=_AUDIO
            )
            assert r.status_code in (401, 403, 404), (query, r.text)
        assert _streaming_store.objects == {}
        assert (await c.get(f"/notes/{other}/attachments", headers=h)).json() == []
        # None of the refusals spent the token on the parent it names.
        ok = await c.post(
            f"/attachments/stream?filename=a.mp3&note_id={nid}", headers=auth, content=_AUDIO
        )
        assert ok.status_code == 201, ok.text


async def test_the_stream_route_still_takes_a_bearer(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _ws, _token = await _signup(c)
        nid = await _note(c, h)
        r = await c.post(
            f"/attachments/stream?filename=a.bin&note_id={nid}",
            headers={**h, "Content-Type": "application/octet-stream"},
            content=_AUDIO,
        )
        assert r.status_code == 201, r.text


async def test_on_the_pg_store_the_curl_is_multipart_and_reports_the_workspace_cap() -> None:
    """Without a streaming store the multipart path stays, and the cap it
    reports is the one the upload will enforce: the workspace's, not the
    config default it used to report."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        cap = 1_234_567
        owner = {**h, "X-Workspace-Role": "owner"}
        ver = (await c.get("/workspaces/me", headers=owner)).json()["version"]
        r = await c.patch(
            "/workspaces/me/settings",
            headers=owner,
            json={"expected_version": ver, "estimate_presets": [1], "attachment_max_bytes": cap},
        )
        assert r.status_code == 200, r.text
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/x/a.pdf"]
        )
        assert out["max_bytes"] == cap
        up = out["uploads"][0]
        assert urlsplit(up["endpoint"]).path == f"/api/notes/{nid}/attachments"
        assert " -F " in up["curl"] and "--upload-file" not in up["curl"]


async def test_a_concurrent_second_use_of_a_streaming_capability_is_refused_at_once(
    _streaming_store: FakeAttachmentStore,
) -> None:
    """The first upload is still streaming when the second starts with the
    same token. The second must be refused, so the file lands once, and
    refused AT ONCE rather than after the first finishes: a replay that waited
    on the claimed row would hold a database connection for the length of
    the upload. Observed failing (2026-12-02) both ways: with the claim after
    the stream (two objects stored) and with a claim that waits on the row
    (the refusal arrived only after the first upload's 1.5 s). At once is an
    order and not a number of seconds: the first does not end until the second
    is answered. As "within a second" it failed on a machine at a load of 120
    (1.51 s and 2.64 s, 2026-12-25) while the answer came before the first ended.
    Capability.sym, ``SECOND_SPEND_REFUSED``, the first still open."""
    import asyncio
    import contextlib

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/x/a.mp3"]
        )
        up = out["uploads"][0]
        first_is_streaming = asyncio.Event()
        second_is_answered = asyncio.Event()
        order: list[str] = []

        async def held_body() -> AsyncIterator[bytes]:
            yield _AUDIO[:1000]
            first_is_streaming.set()
            # A second use that waits for the first waits for ever here: the
            # bound lets the first go on, and the order below says what happened.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(second_is_answered.wait(), 60)
            order.append("the first ends")
            yield _AUDIO[1000:]

        async def second() -> Any:
            await first_is_streaming.wait()
            r = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
            order.append("the second is answered")
            second_is_answered.set()
            return r

        r1, r2 = await asyncio.gather(
            c.post(_target(up), headers=up["headers"], content=held_body()), second()
        )
        assert (r1.status_code, r2.status_code) == (201, 401), (r1.text, r2.text)
        assert order == ["the second is answered", "the first ends"]
        assert len((await c.get(f"/notes/{nid}/attachments", headers=h)).json()) == 1
        assert len(_streaming_store.objects) == 1


# --- found by the security review of 2026-12-02 ------------------------------
#
# Each observed failing (2026-12-02) against the change before these fixes:
# the glob and gzip curls carried the bug; a revoked token was still claimed;
# a failure after the bytes were stored left the object behind with no row.


async def test_the_streaming_curl_turns_off_curl_globbing(
    _streaming_store: FakeAttachmentStore,
) -> None:
    """curl expands ``[]`` and ``{}`` in an ``--upload-file`` path itself,
    after the shell: ``a{b,c}.mp3`` uploaded two other files."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _h, ws, token = await _signup(c)
        nid = await _note(c, _h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/r/a{b,c} [1].mp3"]
        )
        curl = out["uploads"][0]["curl"]
        assert " --globoff " in curl, curl


async def test_a_compressed_file_is_labelled_as_the_compression(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/r/rec.mp3.gz"]
        )
        assert out["uploads"][0]["headers"]["Content-Type"] == "application/gzip"


async def test_a_revoked_token_is_not_claimed() -> None:
    """``authenticate`` checks revocation milliseconds before the spend; the
    spend itself must not spend a token revoked in between."""
    from mycelium_core.db import tenant_session
    from mycelium_core.services import capability_tokens as cap

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        email = f"{uuid.uuid4().hex[:10]}@example.test"
        a = (
            await c.post("/auth/signup", json={"email": email, "password": "pw-strong-123"})
        ).json()
        h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
        ws, uid = a["workspace_id"], a["user_id"]
        nid = await _note(c, h)
    async with tenant_session(ws, uid) as s:
        await s.execute(text("SELECT set_config('app.current_role', 'member', true)"))
        grant = await cap.mint(
            s,
            org_id=uuid.UUID(ws),
            actor_id=uuid.UUID(uid),
            action=cap.ACTION_ATTACHMENT_WRITE,
            resource_kind=cap.RESOURCE_NOTE,
            resource_id=uuid.UUID(nid),
        )
        assert await cap.revoke(
            s, org_id=uuid.UUID(ws), actor_id=uuid.UUID(uid), token_id=grant.token_id
        )
        with pytest.raises(AuthError):
            await cap.spend(s, token_id=grant.token_id)


async def test_a_failure_after_the_bytes_are_stored_leaves_no_orphan(
    _streaming_store: FakeAttachmentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails after ``stream_put`` must remove the object, or a
    token that the rollback leaves unspent buys an unbounded number of
    stored files with no row pointing at them."""
    from mycelium_core.services import audit

    async def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("audit down")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        h, ws, token = await _signup(c)
        nid = await _note(c, h)
        out = await mcp_server.upload_attachment_capability(
            token=token, org_id=ws, parent_kind="note", parent_id=nid, files=["/x/a.mp3"]
        )
        up = out["uploads"][0]
        monkeypatch.setattr(audit, "log", boom)
        for _ in range(2):
            r = await c.post(_target(up), headers=up["headers"], content=_AUDIO)
            assert r.status_code == 500, r.text
        assert _streaming_store.objects == {}


async def test_hostile_names_and_types_store_a_row_for_every_object(
    _streaming_store: FakeAttachmentStore,
) -> None:
    """A NUL in the name and an over-long type used to fail in the database
    after the bytes were stored (500 and an orphan)."""
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        h, _ws, _token = await _signup(c)
        nid = await _note(c, h)
        for name, ctype in (("a%00b.mp3", "audio/mpeg"), ("a.mp3", "audio/" + "x" * 300)):
            r = await c.post(
                f"/attachments/stream?filename={name}&note_id={nid}",
                headers={**h, "Content-Type": ctype},
                content=_AUDIO,
            )
            assert r.status_code == 201, r.text
            assert "\x00" not in r.json()["filename"]
            assert len(r.json()["mime_type"]) <= 160
        rows = (await c.get(f"/notes/{nid}/attachments", headers=h)).json()
        assert len(rows) == len(_streaming_store.objects) == 2
