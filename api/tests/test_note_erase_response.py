"""What ``POST /notes/{id}/erase`` answers (docs/adr/0106): the ids that went,
and by kind and id what was written from the note and stays."""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient
from test_rest_step_keys import _setup  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.services import note_derivation
from mycelium_core.services import tasks as tasks_svc


async def _note(c: AsyncClient, h: dict[str, str], title: str, words: str) -> str:
    r = await c.post("/notes", headers=h, json={"kind": "text", "title": title, "text": words})
    assert r.status_code < 300, r.text
    return str(r.json()["id"])


async def test_the_response_names_what_went_and_what_stays() -> None:
    m = f"zq{uuid.uuid4().hex[:12]}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _raw, tid, user = await _setup(c)
        org = h["X-Workspace-Id"]
        src = await _note(c, h, "source", f"diagnosis {m}")
        async with tenant_session(org, user) as s:
            reads = note_derivation.ReadSet()
            await reads.read_note(s, uuid.UUID(src))
            await reads.hold(s)
            written = await tasks_svc.add_comment(
                s,
                org_id=uuid.UUID(org),
                actor_id=uuid.UUID(user),
                task_id=uuid.UUID(tid),
                body=f"told {m}",
            )
            await note_derivation.record_reads(
                s, org_id=uuid.UUID(org), reads=reads, comment_id=written.id
            )
        r = await c.post(
            "/annotations/comment",
            headers=h,
            json={
                "doc_kind": "task_description",
                "doc_id": tid,
                "body": f"so it is {m}",
                "parent_id": str(written.id),
            },
        )
        assert r.status_code < 300, r.text
        erased = await c.post(f"/notes/{src}/erase", headers=h, json={})
        assert erased.status_code == 200, erased.text
        body = erased.json()
        assert body["note_ids"] == [src]
        # The assistant's comment and the person's reply under it.
        named = {(k["kind"], k["id"]) for k in body["kept"]}
        assert named == {("comment", str(written.id)), ("comment", r.json()["id"])}
        for note_or_comment in named:
            assert note_or_comment[1] not in str({**body, "kept": []})
        read = await c.get(f"/tasks/{tid}/comments", headers=h)
        assert read.status_code == 200 and f"told {m}" in read.text, read.text
