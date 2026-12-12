"""What a note is (``kind``: voice, text, conversation) is a field, so it is
what a reader filters on and what a sender declares (task 04b59727).

"Show me my recordings" is ``kinds=voice`` on the notes list, the same
operation for REST and MCP, applied before paging like every other filter.
An inbound connector (docs/adr/0086) used to make every note ``text``, so a
recording delivered by a voice recorder's automation was not one; the
delivery now says ``note_kind``. A note's kind is fixed once it exists:
a later delivery that names another kind is refused, never ignored.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_core.models.ingest_connector import IngestKind
from mycelium_core.services.ingest_connectors import Delivery


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


async def _person(c: AsyncClient) -> dict[str, str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "Kinds",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _note(c: AsyncClient, h: dict[str, str], kind: str, title: str) -> str:
    r = await c.post("/notes", headers=h, json={"kind": kind, "title": title, "text": title})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _ids(c: AsyncClient, h: dict[str, str], **params: Any) -> set[str]:
    r = await c.get("/notes", headers=h, params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return {n["id"] for n in r.json()["items"]}


async def test_the_list_filters_by_kind_before_paging() -> None:
    async with _client() as c:
        h = await _person(c)
        voice = await _note(c, h, "voice", "call")
        text = await _note(c, h, "text", "idea")
        chat = await _note(c, h, "conversation", "chat")
        # Newer text notes than the recording, so a page of one must still
        # reach it: the filter runs before the limit.
        for i in range(3):
            await _note(c, h, "text", f"later {i}")

        assert await _ids(c, h, kinds="voice") == {voice}
        r = await c.get("/notes", headers=h, params={"kinds": "voice", "limit": 1})
        assert [n["id"] for n in r.json()["items"]] == [voice]
        both = await _ids(c, h, kinds=["voice", "conversation"])
        assert both == {voice, chat}
        assert text in await _ids(c, h)

        r = await c.get("/notes", headers=h, params={"kinds": "podcast"})
        assert r.status_code == 422, r.text


async def _connector(c: AsyncClient, h: dict[str, str]) -> dict[str, str]:
    r = await c.post("/ingest-connectors", headers=h, json={"name": "Recorder", "source": "zapier"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['raw']}"}


async def test_a_delivery_declares_a_recording_and_the_kind_then_stays() -> None:
    async with _client() as c:
        h = await _person(c)
        key = await _connector(c, h)
        body = {
            "kind": "note",
            "external_ref": "rec-1",
            "note_kind": "voice",
            "title": "Call",
            "text": "v1",
        }
        first = await c.post("/api/v1/ingest", headers=key, json=body)
        assert first.status_code == 200, first.text
        note_id = first.json()["target_id"]
        note = (await c.get(f"/notes/{note_id}", headers=h)).json()
        assert note["kind"] == "voice"
        assert await _ids(c, h, kinds="voice") == {note_id}

        # A re-summary that leaves the kind out keeps it.
        same_kind = {k: v for k, v in body.items() if k != "note_kind"}
        r = await c.post("/api/v1/ingest", headers=key, json={**same_kind, "text": "v2"})
        assert r.status_code == 200, r.text
        assert (await c.get(f"/notes/{note_id}", headers=h)).json()["kind"] == "voice"

        # Naming another kind is refused: the note already is a recording.
        r = await c.post(
            "/api/v1/ingest", headers=key, json={**body, "note_kind": "text", "text": "v3"}
        )
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "ingest.note_kind_mismatch"

        # Without note_kind a delivery is a text note, as before.
        plain = await c.post(
            "/api/v1/ingest", headers=key, json={"kind": "note", "external_ref": "doc-1"}
        )
        plain_note = (await c.get(f"/notes/{plain.json()['target_id']}", headers=h)).json()
        assert plain_note["kind"] == "text"


async def test_note_kind_is_refused_on_a_task() -> None:
    async with _client() as c:
        h = await _person(c)
        r = await c.post(
            "/ingest-connectors",
            headers=h,
            json={"name": "R", "source": "zapier", "accepted_kinds": ["task"]},
        )
        key = {"Authorization": f"Bearer {r.json()['raw']}"}
        r = await c.post(
            "/api/v1/ingest",
            headers=key,
            json={"kind": "task", "external_ref": "t-1", "note_kind": "voice"},
        )
        assert r.status_code == 422, r.text


def test_a_delivery_without_note_kind_keeps_the_digest_it_had() -> None:
    """Items already stored carry the digest of a payload with no note kind.
    If leaving note_kind out changed the digest, the next identical delivery
    of every one of them would read as a change and rewrite its note."""
    d = Delivery(kind=IngestKind.note, external_ref="r", title="t", text="x")
    before = {
        "kind": "note",
        "title": "t",
        "text": "x",
        "project_tag_id": None,
        "due_date": None,
        "importance": None,
        "urgency": None,
    }
    canonical = json.dumps(before, sort_keys=True, separators=(",", ":"))
    assert d.digest() == hashlib.sha256(canonical.encode("utf-8")).digest()
