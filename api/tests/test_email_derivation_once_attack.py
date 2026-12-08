"""Adversarial checks of "an email becomes one note and one task at most"
(task 638b8b73), written by a verifier who did not author the change.

The first three tests are expected to hold and pin the claims through the
REST door rather than the service: N concurrent requests, and a note racing
a task on the same message.

The last three are expected to fail on 65265f0e and name defects:

- a repeat call that passes tags (or a project) answers 200 with the first
  target and applies nothing, and nothing in the response says so;
- an email note merged into another note leaves the email pointing at the
  emptied, soft-deleted source: the call answers 409 "restore it", and once
  the source is purged a second note is made from the same email while its
  content lives on in the merge target.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.email_connector import (
    FetchedMessage,
    OutgoingMessage,
    set_connector_override,
)
from mycelium_core.models.note import Note
from mycelium_core.models.task import Task
from mycelium_core.services import notes as notes_svc

N = 8


class _Connector:
    def __init__(self, subject: str) -> None:
        self.subject = subject

    async def fetch(self, *, limit: int = 50) -> list[FetchedMessage]:
        pid = uuid.uuid4().hex
        return [
            FetchedMessage(
                provider_message_id=pid,
                from_addr="alice@example.test",
                to_addrs=["me@example.test"],
                received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
                message_id=f"<{pid}@example.test>",
                subject=self.subject,
                body_text=f"body of {self.subject}",
            )
        ]

    async def send(self, message: OutgoingMessage) -> str:  # pragma: no cover - unused
        return "<x@mycelium>"


@pytest.fixture
def subject() -> Iterator[str]:
    s = f"Attack {uuid.uuid4().hex[:8]}"
    set_connector_override(lambda _a, _s: _Connector(s))
    try:
        yield s
    finally:
        set_connector_override(None)


async def _setup(c: AsyncClient) -> tuple[dict[str, str], dict[str, Any], str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "V",
            },
        )
    ).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    acc = (
        await c.post(
            "/email/accounts",
            headers=h,
            json={
                "provider": "imap_generic",
                "email_address": f"{uuid.uuid4().hex[:8]}@example.test",
                "secret": "pw",
                "imap_host": "imap.example.test",
                "smtp_host": "smtp.example.test",
            },
        )
    ).json()
    assert (await c.post(f"/email/accounts/{acc['id']}/sync", headers=h)).status_code == 200
    mid = (await c.get("/email/messages", headers=h)).json()[0]["id"]
    return h, a, mid


async def _count(a: dict[str, Any], model: type[Note] | type[Task], title: str) -> int:
    async with tenant_session(a["workspace_id"], a["user_id"]) as s:
        return int(
            (
                await s.execute(select(func.count()).select_from(model).where(model.title == title))
            ).scalar_one()
        )


@pytest.mark.parametrize("kind", ["note", "task"])
async def test_n_concurrent_rest_calls_make_one_target(kind: str, subject: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, a, mid = await _setup(c)
        rs = await asyncio.gather(
            *(c.post(f"/email/messages/{mid}/to-{kind}", headers=h, json={}) for _ in range(N))
        )
        assert [r.status_code for r in rs] == [200] * N, [r.text for r in rs]
        ids = {r.json()[f"{kind}_id"] for r in rs}
        assert len(ids) == 1
        msg = (await c.get(f"/email/messages/{mid}", headers=h)).json()
        assert msg[f"linked_{kind}_id"] == ids.pop()
    assert await _count(a, Note if kind == "note" else Task, subject) == 1


async def test_a_note_racing_a_task_on_one_message_makes_one_of_each(subject: str) -> None:
    """Both paths lock the same message row, so they serialize; each sets its
    own column, and the design allows a message to be one note AND one task."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, a, mid = await _setup(c)
        calls = [
            c.post(f"/email/messages/{mid}/to-{k}", headers=h, json={})
            for k in ("note", "task") * (N // 2)
        ]
        rs = await asyncio.gather(*calls)
        assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
        notes = {r.json()["note_id"] for r in rs if "note_id" in r.json()}
        tasks = {r.json()["task_id"] for r in rs if "task_id" in r.json()}
        assert len(notes) == 1 and len(tasks) == 1
        msg = (await c.get(f"/email/messages/{mid}", headers=h)).json()
        assert msg["linked_note_id"] == notes.pop()
        assert msg["linked_task_id"] == tasks.pop()
    assert await _count(a, Note, subject) == 1
    assert await _count(a, Task, subject) == 1


async def test_restore_after_trash_answers_the_same_note_over_rest(subject: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, a, mid = await _setup(c)
        first = (await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})).json()
        nid = uuid.UUID(first["note_id"])
        async with tenant_session(a["workspace_id"], a["user_id"]) as s:
            v = (await s.execute(select(Note.version).where(Note.id == nid))).scalar_one()
            await notes_svc.soft_delete_note(
                s,
                org_id=uuid.UUID(a["workspace_id"]),
                actor_id=uuid.UUID(a["user_id"]),
                note_id=nid,
                expected_version=int(v),
            )
        r = await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})
        assert r.status_code == 409 and "note_in_trash" in r.text, r.text


async def test_a_repeat_with_new_tags_does_not_drop_them_silently(subject: str) -> None:
    """DEFECT. The caller asks for a tag on the repeat; the answer is 200 with
    the first note, the tag is not on it, and nothing in the response tells
    the caller its request was not applied."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, a, mid = await _setup(c)
        first = await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})
        tag = (await c.post("/tags", headers=h, json={"kind": "generic", "name": "late"})).json()
        again = await c.post(
            f"/email/messages/{mid}/to-note", headers=h, json={"tag_ids": [tag["id"]]}
        )
        assert again.json()["note_id"] == first.json()["note_id"]
        nid = uuid.UUID(again.json()["note_id"])
        async with tenant_session(a["workspace_id"], a["user_id"]) as s:
            tags = (await notes_svc.tags_by_note(s, note_ids=[nid])).get(nid, [])
        applied = str(tag["id"]) in {str(t.id) for t in tags}
        reported = again.status_code != 200 or any(
            k in again.json() for k in ("already_linked", "created", "existing")
        )
        assert applied or reported, (
            f"status={again.status_code} body={again.json()} tag applied={applied}"
        )


async def test_a_merged_email_note_answers_with_where_its_content_lives(subject: str) -> None:
    """DEFECT. merge_notes soft-deletes the email's note and moves its parts
    into the target. The email still points at the emptied source: to-note
    answers 409 "restore it", which would undo nothing of the merge."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, _a, mid = await _setup(c)
        src = (await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})).json()
        tgt = (await c.post("/notes", headers=h, json={"kind": "text", "text": "hub"})).json()
        m = await c.post(
            "/notes/merge",
            headers=h,
            json={"source_note_id": src["note_id"], "target_note_id": tgt["id"]},
        )
        assert m.status_code == 200, m.text
        r = await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})
        assert r.status_code == 200 and r.json()["note_id"] == tgt["id"], (
            f"status={r.status_code} body={r.text}"
        )


async def test_a_merged_then_purged_email_note_is_not_made_twice(subject: str) -> None:
    """DEFECT. After the merged-away source is purged (SET NULL clears the
    link), the next call makes a second note from the same email, while
    the first one's content lives on in the merge target."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, a, mid = await _setup(c)
        src = (await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})).json()
        tgt = (await c.post("/notes", headers=h, json={"kind": "text", "text": "hub"})).json()
        m = await c.post(
            "/notes/merge",
            headers=h,
            json={"source_note_id": src["note_id"], "target_note_id": tgt["id"]},
        )
        assert m.status_code == 200, m.text
        async with tenant_session(a["workspace_id"], a["user_id"]) as s:
            await s.execute(delete(Note).where(Note.id == uuid.UUID(src["note_id"])))
        r = await c.post(f"/email/messages/{mid}/to-note", headers=h, json={})
        assert r.status_code == 200
        assert r.json()["note_id"] == tgt["id"], (
            f"a second note {r.json()['note_id']} was made; the content is in {tgt['id']}"
        )
