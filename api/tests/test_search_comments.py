"""A sentence from a comment finds the task or the note it was written on
(task 5b1d64f0, docs/adr/0120).

Measured through ``POST /search``, the endpoint the SPA's task search box
and command palette call, with the default kinds and with the task kind
alone. The comment is never a row of its own: it takes its parent's slot and
is named by ``comment_id``.

Every assertion reads ``comment_id``, never the presence of the parent alone:
the fake embedder gives the dense stage a neighbour for any query, so the
task's own blob comes back on a word it does not contain, and "the task was
found" would pass with no comment indexed at all.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.embedder import set_embedder_override


@pytest.fixture
def _fake_embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _signup(c: AsyncClient) -> dict[str, str]:
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "comments",
        },
    )
    a = r.json()
    h = {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }
    # The resync embeds through the metered path, as the task's own blob.
    await c.post("/billing/grant", headers=h, json={"amount": "100"})
    await c.post(
        "/billing/rate-cards",
        headers=h,
        json={
            "model_id": FakeEmbedder.model_id,
            "provider": "local",
            "credits_per_input": "0.001",
        },
    )
    return h


async def _task(c: AsyncClient, h: dict[str, str], title: str) -> dict[str, Any]:
    r = await c.post("/tasks", headers=h, json={"title": title})
    assert r.status_code in (200, 201), r.text
    return dict(r.json())


async def _comment(
    c: AsyncClient, h: dict[str, str], *, doc_kind: str, doc_id: str, body: str
) -> dict[str, Any]:
    r = await c.post(
        "/annotations/comment",
        headers=h,
        json={"doc_kind": doc_kind, "doc_id": doc_id, "body": body},
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _search(c: AsyncClient, h: dict[str, str], q: str, **extra: Any) -> list[dict[str, Any]]:
    r = await c.post("/search", headers=h, json={"q": q, "limit": 10, **extra})
    assert r.status_code == 200, r.text
    return list(r.json())


async def test_a_sentence_of_a_task_comment_finds_the_task(_fake_embedder: None) -> None:
    """The word is only in the comment: the task comes back as a task row,
    with the comment named, through the task search box (``kinds=['task']``)
    and through the palette's default kinds."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = await _task(c, h, "Configurare il backup notturno")
        comment = await _comment(
            c,
            h,
            doc_kind="task_description",
            doc_id=task["id"],
            body="il disco di destinazione zorbluvane va smontato prima",
        )

        for kinds in (["task"], None):
            extra = {"kinds": kinds} if kinds else {}
            hits = await _search(c, h, "zorbluvane", **extra)
            rows = [x for x in hits if x.get("task_id") == task["id"]]
            assert len(rows) == 1, f"kinds={kinds}: one task row expected, got {hits}"
            assert rows[0]["kind"] == "task"
            assert rows[0]["comment_id"] == comment["id"]
            assert rows[0]["title"] == "Configurare il backup notturno"
            assert not any(x["kind"] == "blob" for x in hits), (
                f"kinds={kinds}: a comment blob must not surface as an opaque row: {hits}"
            )


async def test_a_task_with_many_matching_comments_takes_one_slot(_fake_embedder: None) -> None:
    """Three comments and the title all match: one row for the task, and a
    second task that matches once still has a row on the page."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        busy = await _task(c, h, "Diario quixmorbel")
        for i in range(3):
            await _comment(
                c,
                h,
                doc_kind="task_description",
                doc_id=busy["id"],
                body=f"passo {i}: ancora quixmorbel da sistemare",
            )
        quiet = await _task(c, h, "Altro lavoro")
        await _comment(
            c, h, doc_kind="task_description", doc_id=quiet["id"], body="una volta quixmorbel"
        )

        hits = await _search(c, h, "quixmorbel", kinds=["task"], limit=2)
        by_task = {}
        for x in hits:
            assert x["task_id"] not in by_task, f"a task must take one slot: {hits}"
            by_task[x["task_id"]] = x
        assert busy["id"] in by_task and quiet["id"] in by_task, hits
        # The quiet task is on the page through its comment, not padding.
        assert by_task[quiet["id"]]["comment_id"] is not None, hits


async def test_a_deleted_comment_stops_finding_its_task(_fake_embedder: None) -> None:
    """Soft delete hides the hit (and ``include_deleted`` shows it again);
    purge erases it for good."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = await _task(c, h, "Compito qualsiasi")
        comment = await _comment(
            c, h, doc_kind="task_description", doc_id=task["id"], body="parola plimbravot"
        )
        before = await _search(c, h, "plimbravot")
        assert any(x.get("comment_id") == comment["id"] for x in before), before

        r = await c.delete(
            f"/annotations/{comment['id']}",
            headers=h,
            params={"expected_version": comment["version"]},
        )
        assert r.status_code == 200, r.text
        after = await _search(c, h, "plimbravot")
        assert not any(x.get("comment_id") == comment["id"] for x in after), after
        shown = await _search(c, h, "plimbravot", include_deleted=True)
        assert any(x.get("comment_id") == comment["id"] for x in shown), shown

        r = await c.post(f"/annotations/{comment['id']}/purge", headers=h)
        assert r.status_code == 204, r.text
        # Default kinds include the blob branch: an orphan of the purged
        # comment would come back there, as an opaque row quoting its text.
        gone = await _search(c, h, "plimbravot", include_deleted=True)
        assert not any(x.get("comment_id") == comment["id"] for x in gone), gone
        assert not any("plimbravot" in (x.get("snippet") or "") for x in gone), gone


async def test_a_comment_is_hidden_with_its_deleted_task(_fake_embedder: None) -> None:
    """The comment is live, its task is in the bin: no row by the comment."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = await _task(c, h, "Compito da cestinare")
        comment = await _comment(
            c, h, doc_kind="task_description", doc_id=task["id"], body="frase vrenkoltash"
        )
        r = await c.post(
            f"/tasks/{task['id']}/delete", headers=h, json={"expected_version": task["version"]}
        )
        assert r.status_code < 300, r.text
        hits = await _search(c, h, "vrenkoltash")
        assert not any(x.get("task_id") == task["id"] for x in hits), hits
        assert not any(x.get("comment_id") == comment["id"] for x in hits), hits
        assert not any(x["kind"] == "blob" for x in hits), hits


async def test_a_task_out_of_the_index_keeps_its_comments_out(_fake_embedder: None) -> None:
    """``index_scope='none'`` on the task: its comments are not searchable
    either, and come back when the task is indexed again."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = await _task(c, h, "Compito riservato")
        comment = await _comment(
            c, h, doc_kind="task_description", doc_id=task["id"], body="segreto trumbelwisk"
        )
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=h,
            json={"expected_version": task["version"], "index_scope": "none"},
        )
        assert r.status_code == 200, r.text
        hits = await _search(c, h, "trumbelwisk", include_deleted=True)
        assert not any(x.get("comment_id") == comment["id"] for x in hits), hits
        assert not any(x["kind"] == "blob" for x in hits), hits

        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=h,
            json={"expected_version": r.json()["version"], "index_scope": "org"},
        )
        assert r.status_code == 200, r.text
        back = await _search(c, h, "trumbelwisk")
        assert any(x.get("comment_id") == comment["id"] for x in back), back


async def test_a_task_comment_follows_the_tasks_tags(_fake_embedder: None) -> None:
    """A tag put on the task after the comment was written reaches the
    comment's blobs: the search filtered by that tag still finds the task
    by the comment's sentence."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = await _task(c, h, "Compito etichettato")
        comment = await _comment(
            c, h, doc_kind="task_description", doc_id=task["id"], body="voce glorpintesh"
        )
        tag = (await c.post("/tags", headers=h, json={"kind": "generic", "name": "rosso"})).json()
        r = await c.post(f"/tasks/{task['id']}/tags", headers=h, json={"tag_id": tag["id"]})
        assert r.status_code == 204, r.text

        hits = await _search(c, h, "glorpintesh", kinds=["task"], tag_ids=[tag["id"]])
        assert any(x.get("comment_id") == comment["id"] for x in hits), hits


async def test_a_note_annotation_finds_its_note(_fake_embedder: None) -> None:
    """An annotation on a part: the note comes back as a note row on that
    part, with the annotation named, and once however many parts match."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        note = (
            await c.post(
                "/notes",
                headers=h,
                json={"kind": "text", "title": "Verbale", "text": "testo della riunione"},
            )
        ).json()
        parts = (await c.get(f"/notes/{note['id']}/parts", headers=h)).json()
        part_id = parts[0]["id"]
        comment = await _comment(
            c, h, doc_kind="note_part", doc_id=part_id, body="manca il punto snorfelquat"
        )

        hits = await _search(c, h, "snorfelquat")
        rows = [x for x in hits if x.get("note_id") == note["id"]]
        assert len(rows) == 1, hits
        assert rows[0]["kind"] == "note"
        assert rows[0]["part_id"] == part_id
        assert rows[0]["comment_id"] == comment["id"]
        assert not any(x["kind"] == "blob" for x in hits), hits


async def test_an_edited_comment_is_found_by_its_new_words(_fake_embedder: None) -> None:
    """An edit is a Core UPDATE that no mapper listener sees: the new words
    find the task, the old ones no longer do."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = await _task(c, h, "Compito modificato")
        comment = await _comment(
            c, h, doc_kind="task_description", doc_id=task["id"], body="prima frunklewod"
        )
        r = await c.patch(
            f"/annotations/{comment['id']}",
            headers=h,
            json={"expected_version": comment["version"], "body": "poi brindlequax"},
        )
        assert r.status_code == 200, r.text

        new = await _search(c, h, "brindlequax")
        assert any(x.get("comment_id") == comment["id"] for x in new), new
        # The old words are gone from the index. Not "the comment is not
        # returned": its new blob is a dense neighbour of any query here.
        old = await _search(c, h, "frunklewod")
        assert not any("frunklewod" in (x.get("snippet") or "") for x in old), old
