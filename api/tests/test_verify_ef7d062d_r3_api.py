"""Independent verification of task ef7d062d at f2f4dcb5 (docs/adr/0106), as
a person meets it over REST: a note merged twice, and a reply under a comment
a model wrote, are read or found after the erasure of the source."""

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


async def _found(c: AsyncClient, h: dict[str, str], m: str) -> list[str]:
    """What a search by the exact words shows, both surfaces."""
    r = await c.post("/search", headers=h, json={"q": m})
    assert r.status_code == 200, r.text
    b = await c.post(
        "/memory/search", headers=h, json={"query": m, "operation_id": uuid.uuid4().hex}
    )
    assert b.status_code == 200, b.text
    hits = (r.json() if isinstance(r.json(), list) else r.json()["hits"]) + b.json()
    return [str(x) for x in hits if m in str(x)]


async def test_a_note_merged_twice_is_not_read_after_the_erasure_of_the_first() -> None:
    m = f"zq{uuid.uuid4().hex[:12]}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _raw, _tid, _user = await _setup(c)
        src = await _note(c, h, "source", f"diagnosis {m}")
        one = await _note(c, h, "one", "own words one")
        two = await _note(c, h, "two", "own words two")
        for a, b in ((src, one), (one, two)):
            r = await c.post(
                "/notes/merge", headers=h, json={"source_note_id": a, "target_note_id": b}
            )
            assert r.status_code < 300, r.text
        assert await _found(c, h, m)
        erased = await c.post(f"/notes/{src}/erase", headers=h, json={})
        assert erased.status_code == 200, erased.text
        read = await c.get(f"/notes/{two}", headers=h)
        assert (m in read.text, len(await _found(c, h, m))) == (False, 0), erased.text


async def test_a_reply_that_went_with_its_comment_is_not_found() -> None:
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
        assert await _found(c, h, m)
        erased = await c.post(f"/notes/{src}/erase", headers=h, json={})
        assert erased.status_code == 200, erased.text
        assert await _found(c, h, m) == [], erased.text
